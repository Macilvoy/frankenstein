from uuid import uuid4

import pytest

from core.inference_ipc_protocol import FrameKind, InferenceFrame, InferenceProtocolError
from core.inference_stream_state import InferenceStreamValidator, StreamState


def test_stream_requires_request_then_response_and_terminal_end():
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)

    assert validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id)) is StreamState.REQUEST_OPEN
    assert validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"prompt")) is StreamState.REQUEST_OPEN
    assert validator.accept(InferenceFrame(FrameKind.REQUEST_END, stream_id)) is StreamState.REQUEST_COMPLETE
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_START, stream_id, b'{"status":200}')) is StreamState.RESPONSE_OPEN
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_DATA, stream_id, b"chunk")) is StreamState.RESPONSE_OPEN
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_END, stream_id)) is StreamState.COMPLETE
    with pytest.raises(InferenceProtocolError, match="stream_already_terminal"):
        validator.accept(InferenceFrame(FrameKind.RESPONSE_DATA, stream_id, b"late"))


@pytest.mark.parametrize(
    ("frames", "code"),
    [
        ([FrameKind.REQUEST_DATA], "invalid_stream_transition"),
        ([FrameKind.REQUEST_START, FrameKind.RESPONSE_START], "invalid_stream_transition"),
        ([FrameKind.REQUEST_START, FrameKind.REQUEST_END, FrameKind.REQUEST_END], "invalid_stream_transition"),
        ([FrameKind.REQUEST_START, FrameKind.REQUEST_END, FrameKind.RESPONSE_START, FrameKind.REQUEST_DATA], "invalid_stream_transition"),
    ],
)
def test_invalid_stream_transitions_are_rejected(frames, code):
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)
    for kind in frames:
        with pytest.raises(InferenceProtocolError, match=code):
            validator.accept(InferenceFrame(kind, stream_id))
            break
        # Advance valid preceding frames; the failing transition is last.
        if kind is FrameKind.REQUEST_START:
            validator.accept(InferenceFrame(kind, stream_id))
        elif kind is FrameKind.REQUEST_END:
            validator.accept(InferenceFrame(kind, stream_id))


def test_stream_enforces_aggregate_request_and_response_budgets():
    stream_id = uuid4()
    validator = InferenceStreamValidator(
        stream_id, max_request_bytes=4, max_response_bytes=3,
    )
    validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id))
    validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"1234"))
    with pytest.raises(InferenceProtocolError, match="request_budget_exceeded"):
        validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"5"))

    response_id = uuid4()
    response = InferenceStreamValidator(
        response_id, max_request_bytes=4, max_response_bytes=3,
    )
    response.accept(InferenceFrame(FrameKind.REQUEST_START, response_id))
    response.accept(InferenceFrame(FrameKind.REQUEST_END, response_id))
    response.accept(InferenceFrame(FrameKind.RESPONSE_START, response_id))
    response.accept(InferenceFrame(FrameKind.RESPONSE_DATA, response_id, b"123"))
    with pytest.raises(InferenceProtocolError, match="response_budget_exceeded"):
        response.accept(InferenceFrame(FrameKind.RESPONSE_DATA, response_id, b"4"))


def test_stream_rejects_wrong_stream_id_and_supports_cancel():
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)
    with pytest.raises(InferenceProtocolError, match="stream_id_mismatch"):
        validator.accept(InferenceFrame(FrameKind.REQUEST_START, uuid4()))
    validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id))
    assert validator.accept(InferenceFrame(FrameKind.CANCEL, stream_id)) is StreamState.CANCELLED
