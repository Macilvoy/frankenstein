from uuid import uuid4

import pytest

from core.inference_ipc_protocol import (
    MAX_CONTROL_PAYLOAD_BYTES,
    MAX_DATA_PAYLOAD_BYTES,
    FrameKind,
    InferenceFrame,
    InferenceProtocolError,
    decode_control,
    decode_frame,
    encode_control,
    encode_frame,
)


def test_binary_data_frame_round_trips_without_text_encoding():
    stream_id = uuid4()
    payload = bytes(range(256)) * 32
    encoded = encode_frame(InferenceFrame(FrameKind.RESPONSE_DATA, stream_id, payload))

    decoded = decode_frame(encoded)

    assert decoded.kind is FrameKind.RESPONSE_DATA
    assert decoded.stream_id == stream_id
    assert decoded.payload == payload


@pytest.mark.parametrize(
    ("kind", "metadata"),
    [
        (FrameKind.REQUEST_START, {"method": "POST", "path": "/v1/chat/completions"}),
        (FrameKind.RESPONSE_START, {"status": 200, "content_type": "text/event-stream"}),
        (FrameKind.ERROR, {"code": "upstream_unavailable"}),
    ],
)
def test_control_frame_round_trips(kind, metadata):
    stream_id = uuid4()

    encoded = encode_control(kind, stream_id, metadata)
    decoded = decode_frame(encoded)

    assert decoded.kind is kind
    assert decoded.stream_id == stream_id
    assert decode_control(decoded) == metadata


def test_end_and_cancel_frames_must_not_have_payload():
    for kind in (FrameKind.REQUEST_END, FrameKind.RESPONSE_END, FrameKind.CANCEL):
        with pytest.raises(InferenceProtocolError, match="unexpected_control_payload"):
            InferenceFrame(kind, uuid4(), b"unexpected")


def test_data_frame_is_bounded():
    with pytest.raises(InferenceProtocolError, match="payload_too_large"):
        InferenceFrame(
            FrameKind.REQUEST_DATA, uuid4(), b"x" * (MAX_DATA_PAYLOAD_BYTES + 1),
        )


def test_control_frame_is_bounded():
    with pytest.raises(InferenceProtocolError, match="payload_too_large"):
        InferenceFrame(
            FrameKind.REQUEST_START, uuid4(),
            b'{"padding":"' + b"x" * MAX_CONTROL_PAYLOAD_BYTES + b'"}',
        )


@pytest.mark.parametrize(
    ("wire", "code"),
    [
        (b"", "truncated_frame"),
        (b"\x00\x00\x00\x01x", "invalid_frame_length"),
        (b"\x00\x00\x00\x14" + b"x" * 20, "unsupported_version"),
        (b"\x00\x00\x00\x14\x01\xff" + b"0" * 18, "invalid_frame_header"),
    ],
)
def test_malformed_frames_fail_with_safe_codes(wire, code):
    with pytest.raises(InferenceProtocolError) as exc:
        decode_frame(wire)
    assert exc.value.code == code


def test_frame_length_mismatch_is_rejected():
    encoded = encode_frame(InferenceFrame(FrameKind.REQUEST_END, uuid4()))
    with pytest.raises(InferenceProtocolError, match="frame_length_mismatch"):
        decode_frame(encoded + b"x")


@pytest.mark.parametrize(
    "payload",
    [
        b'{"route":"/v1/chat/completions","route":"/admin"}',
        b'{"value":NaN}',
        b'[]',
        b'not-json',
    ],
)
def test_control_payload_rejects_ambiguous_or_invalid_json(payload):
    wire = b"\x00\x00\x00" + (bytes([len(payload) + 18])) + b"\x01\x01" + uuid4().bytes + payload
    with pytest.raises(InferenceProtocolError):
        decode_frame(wire)


def test_non_json_data_is_allowed_for_streaming():
    stream_id = uuid4()
    frame = InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b"\xff\x00\x80")
    assert decode_frame(encode_frame(frame)) == frame
