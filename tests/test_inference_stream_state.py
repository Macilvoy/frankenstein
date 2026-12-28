from uuid import uuid4

import pytest

from core.inference_ipc_protocol import FrameKind, InferenceFrame, InferenceProtocolError
from core.inference_stream_state import InferenceStreamValidator, StreamState


def test_stream_requires_request_then_response_and_terminal_end():
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)

    assert validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id, b'{}')) is StreamState.REQUEST_OPEN
    assert validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"prompt")) is StreamState.REQUEST_OPEN
    assert validator.accept(InferenceFrame(FrameKind.REQUEST_END, stream_id)) is StreamState.REQUEST_COMPLETE
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_START, stream_id, b'{"status":200}')) is StreamState.RESPONSE_OPEN
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_DATA, stream_id, b"chunk")) is StreamState.RESPONSE_OPEN
    assert validator.accept(InferenceFrame(FrameKind.RESPONSE_END, stream_id)) is StreamState.COMPLETE
    with pytest.raises(InferenceProtocolError, match="stream_already_terminal"):
        validator.accept(InferenceFrame(FrameKind.RESPONSE_DATA, stream_id, b"late"))


@pytest.mark.parametrize(
    ("prefix", "invalid_kind"),
    [
        ([], FrameKind.REQUEST_DATA),
        ([FrameKind.REQUEST_START], FrameKind.RESPONSE_START),
        ([FrameKind.REQUEST_START, FrameKind.REQUEST_END], FrameKind.REQUEST_END),
        (
            [FrameKind.REQUEST_START, FrameKind.REQUEST_END, FrameKind.RESPONSE_START],
            FrameKind.REQUEST_DATA,
        ),
    ],
)
def test_invalid_stream_transitions_are_rejected(prefix, invalid_kind):
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)
    for kind in prefix:
        validator.accept(InferenceFrame(kind, stream_id, b'{}' if kind in (FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR) else b''))
    with pytest.raises(InferenceProtocolError, match="invalid_stream_transition"):
        validator.accept(InferenceFrame(invalid_kind, stream_id, b'{}' if invalid_kind in (FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR) else b''))

def test_stream_enforces_aggregate_request_and_response_budgets():
    stream_id = uuid4()
    validator = InferenceStreamValidator(
        stream_id, max_request_bytes=4, max_response_bytes=3,
    )
    validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id, b'{}'))
    validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"1234"))
    with pytest.raises(InferenceProtocolError, match="request_budget_exceeded"):
        validator.accept(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"5"))
    assert validator.state is StreamState.FAILED

    response_id = uuid4()
    response = InferenceStreamValidator(
        response_id, max_request_bytes=4, max_response_bytes=3,
    )
    response.accept(InferenceFrame(FrameKind.REQUEST_START, response_id, b'{}'))
    response.accept(InferenceFrame(FrameKind.REQUEST_END, response_id))
    response.accept(InferenceFrame(FrameKind.RESPONSE_START, response_id, b'{}'))
    response.accept(InferenceFrame(FrameKind.RESPONSE_DATA, response_id, b"123"))
    with pytest.raises(InferenceProtocolError, match="response_budget_exceeded"):
        response.accept(InferenceFrame(FrameKind.RESPONSE_DATA, response_id, b"4"))
    assert response.state is StreamState.FAILED


def test_stream_rejects_wrong_stream_id_and_supports_cancel():
    stream_id = uuid4()
    validator = InferenceStreamValidator(stream_id)
    with pytest.raises(InferenceProtocolError, match="stream_id_mismatch"):
        validator.accept(InferenceFrame(FrameKind.REQUEST_START, uuid4(), b'{}'))
    validator.accept(InferenceFrame(FrameKind.REQUEST_START, stream_id, b'{}'))
    assert validator.accept(InferenceFrame(FrameKind.CANCEL, stream_id)) is StreamState.CANCELLED
