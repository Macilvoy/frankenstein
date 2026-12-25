import base64
import json
import tempfile

import pytest

from core.credentials.redaction import SecretRedactor
from integrations.windows_process_supervision import SupervisorRequest
from integrations.windows_supervisor_capture import RedactedOutputSpool
from integrations.windows_supervisor_control import (
    SupervisorControlPlaneError,
    WindowsSupervisorControlPlane,
)

CAPABILITY = "Y2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2M"
EXECUTION = "execution-1"


class Child:
    def __init__(self, exit_code=None):
        self.exit_code = exit_code
        self.cancel_calls = 0

    def poll_exit_code(self):
        return self.exit_code

    def cancel(self):
        self.cancel_calls += 1


class PipeService:
    def __init__(self):
        self.calls = 0

    def serve(self, handler, *, terminal_acknowledged):
        self.calls += 1
        assert callable(handler)
        assert terminal_acknowledged()
        return 1


def make_request(operation, **values):
    return SupervisorRequest(
        request_id="1" * 32,
        execution_id=EXECUTION,
        capability=CAPABILITY,
        operation=operation,
        **values,
    )


def make_capture():
    stream = tempfile.TemporaryFile(mode="w+b")
    return stream, RedactedOutputSpool(stream, SecretRedactor())


def test_control_plane_reports_child_and_capture_lifecycle():
    stream, capture = make_capture()
    child = Child()
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=child, capture=capture
    )
    assert json.loads(plane.handle(make_request("status")))["state"] == "running"
    child.exit_code = 7
    assert json.loads(plane.handle(make_request("status")))["state"] == "output_draining"
    capture.feed(b"final output")
    capture.finish()
    status = json.loads(plane.handle(make_request("status")))
    assert status == {
        "cancel_requested": False,
        "capture_sequence": 1,
        "exit_code": 7,
        "state": "terminal",
    }
    stream.close()


def test_control_plane_returns_bounded_output_as_base64():
    stream, capture = make_capture()
    capture.feed(b"visible output")
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=Child(), capture=capture
    )
    response = json.loads(plane.handle(make_request(
        "read_output", after_sequence=0, max_bytes=1024
    )))
    assert base64.b64decode(response["payload_base64"]) == b"visible output"
    assert response["through_sequence"] == 1
    assert response["terminal"] is False
    stream.close()


def test_control_plane_cancellation_is_idempotent_after_exit():
    stream, capture = make_capture()
    child = Child()
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=child, capture=capture
    )
    first = json.loads(plane.handle(make_request("cancel")))
    assert first["cancel_requested"] is True
    assert child.cancel_calls == 1
    child.exit_code = 0
    second = json.loads(plane.handle(make_request("cancel")))
    assert second["cancel_requested"] is True
    assert child.cancel_calls == 1
    stream.close()


def test_terminal_ack_requires_child_exit_and_finalized_capture():
    stream, capture = make_capture()
    child = Child()
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=child, capture=capture,
        persist_terminal_ack=lambda: True,
    )
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response == {
        "acknowledged": False,
        "stage": "terminal_check",
        "error_type": "SupervisorControlPlaneError",
        "error_code": "terminal_not_ready",
    }
    child.exit_code = 0
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response["stage"] == "terminal_check"
    capture.finish()
    assert json.loads(plane.handle(make_request("ack_terminal"))) == {"acknowledged": True}
    assert plane.terminal_acknowledged
    with pytest.raises(SupervisorControlPlaneError, match="already acknowledged"):
        plane.handle(make_request("status"))
    stream.close()


def test_control_plane_rejects_invalid_child_contract_and_exit_code():
    _, capture = make_capture()
    with pytest.raises(TypeError, match="poll_exit_code"):
        WindowsSupervisorControlPlane(
            pipe_service=PipeService(), child=object(), capture=capture
        )

    class BadChild(Child):
        def poll_exit_code(self):
            return True

    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=BadChild(), capture=capture
    )
    with pytest.raises(SupervisorControlPlaneError, match="exit code"):
        plane.handle(make_request("status"))


def test_terminal_ack_fails_closed_without_durable_persistence_callback():
    stream, capture = make_capture()
    child = Child(exit_code=0)
    capture.finish()
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=child, capture=capture
    )
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response["stage"] == "persistence_callback"
    assert not plane.terminal_acknowledged
    stream.close()


def test_terminal_ack_persistence_failure_does_not_acknowledge_execution():
    stream, capture = make_capture()
    capture.finish()
    calls = []
    def persist():
        calls.append(True)
        raise OSError("disk unavailable")
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=Child(exit_code=0), capture=capture,
        persist_terminal_ack=persist,
    )
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response == {
        "acknowledged": False,
        "stage": "persist_terminal_ack",
        "error_type": "OSError",
        "error_code": "persistence_failed",
    }
    assert calls == [True]
    assert not plane.terminal_acknowledged
    stream.close()



def test_terminal_ack_exposes_allowlisted_lifecycle_failure_code():
    stream, capture = make_capture()
    capture.finish()

    class JournalFailure(RuntimeError):
        code = "journal_discovery_failed"

    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=Child(exit_code=0), capture=capture,
        persist_terminal_ack=lambda: (_ for _ in ()).throw(JournalFailure()),
    )
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response == {
        "acknowledged": False,
        "stage": "persist_terminal_ack",
        "error_type": "JournalFailure",
        "error_code": "journal_discovery_failed",
    }
    assert not plane.terminal_acknowledged
    stream.close()


def test_terminal_ack_rejects_callback_without_durable_confirmation():
    stream, capture = make_capture()
    capture.finish()
    plane = WindowsSupervisorControlPlane(
        pipe_service=PipeService(), child=Child(exit_code=0), capture=capture,
        persist_terminal_ack=lambda: None,
    )
    response = json.loads(plane.handle(make_request("ack_terminal")))
    assert response["stage"] == "persistence_confirmation"
    assert not plane.terminal_acknowledged
    stream.close()
