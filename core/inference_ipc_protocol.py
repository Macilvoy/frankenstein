"""Bounded binary framing for supervisor-owned inference IPC.

This protocol carries inference request/response streams over an authenticated
local transport. It deliberately does not authenticate peers or resolve
credentials; those remain responsibilities of the platform transport and
trusted supervisor composition.
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from enum import IntEnum
from uuid import UUID

PROTOCOL_VERSION = 1
MAX_CONTROL_PAYLOAD_BYTES = 64 * 1024
MAX_DATA_PAYLOAD_BYTES = 256 * 1024
_HEADER = struct.Struct("!BB16s")
_LENGTH = struct.Struct("!I")
MIN_FRAME_BYTES = _HEADER.size
MAX_FRAME_BYTES = _HEADER.size + MAX_DATA_PAYLOAD_BYTES


class InferenceProtocolError(ValueError):
    """Safe framing failure that never includes untrusted payload contents."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class FrameKind(IntEnum):
    REQUEST_START = 1
    REQUEST_DATA = 2
    REQUEST_END = 3
    RESPONSE_START = 4
    RESPONSE_DATA = 5
    RESPONSE_END = 6
    CANCEL = 7
    ERROR = 8


@dataclass(frozen=True, slots=True)
class InferenceFrame:
    kind: FrameKind
    stream_id: UUID
    payload: bytes = b""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, FrameKind):
            raise InferenceProtocolError("invalid_frame_kind")
        if not isinstance(self.stream_id, UUID):
            raise InferenceProtocolError("invalid_stream_id")
        if not isinstance(self.payload, bytes):
            raise InferenceProtocolError("invalid_payload")
        limit = (
            MAX_DATA_PAYLOAD_BYTES
            if self.kind in (FrameKind.REQUEST_DATA, FrameKind.RESPONSE_DATA)
            else MAX_CONTROL_PAYLOAD_BYTES
        )
        if len(self.payload) > limit:
            raise InferenceProtocolError("payload_too_large")
        if self.kind in (
            FrameKind.REQUEST_END, FrameKind.RESPONSE_END, FrameKind.CANCEL,
        ) and self.payload:
            raise InferenceProtocolError("unexpected_control_payload")
        if self.kind in (FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR):
            _decode_control_payload(self.payload)


def _decode_control_payload(payload: bytes) -> dict[str, object]:
    if not payload or len(payload) > MAX_CONTROL_PAYLOAD_BYTES:
        raise InferenceProtocolError("invalid_control_payload")
    try:
        value = json.loads(
            payload.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
        )
    except InferenceProtocolError:
        raise
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise InferenceProtocolError("invalid_control_payload") from None
    if not isinstance(value, dict):
        raise InferenceProtocolError("invalid_control_payload")
    return value


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InferenceProtocolError("duplicate_control_field")
        result[key] = value
    return result


def encode_frame(frame: InferenceFrame) -> bytes:
    if not isinstance(frame, InferenceFrame):
        raise TypeError("frame must be an InferenceFrame")
    body = _HEADER.pack(PROTOCOL_VERSION, int(frame.kind), frame.stream_id.bytes)
    body += frame.payload
    return _LENGTH.pack(len(body)) + body


def decode_frame(data: bytes) -> InferenceFrame:
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    if len(data) < _LENGTH.size:
        raise InferenceProtocolError("truncated_frame")
    declared = _LENGTH.unpack(data[:4])[0]
    if declared < MIN_FRAME_BYTES or declared > MAX_FRAME_BYTES:
        raise InferenceProtocolError("invalid_frame_length")
    if len(data) < _LENGTH.size + MIN_FRAME_BYTES:
        raise InferenceProtocolError("truncated_frame")
    if declared != len(data) - _LENGTH.size:
        raise InferenceProtocolError("frame_length_mismatch")
    version, kind_value, stream_bytes = _HEADER.unpack(data[4:4 + MIN_FRAME_BYTES])
    if version != PROTOCOL_VERSION:
        raise InferenceProtocolError("unsupported_version")
    try:
        kind = FrameKind(kind_value)
        stream_id = UUID(bytes=stream_bytes)
    except ValueError:
        raise InferenceProtocolError("invalid_frame_header") from None
    return InferenceFrame(kind=kind, stream_id=stream_id, payload=data[4 + MIN_FRAME_BYTES:])


def encode_control(kind: FrameKind, stream_id: UUID, value: dict[str, object]) -> bytes:
    if kind not in (FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR):
        raise InferenceProtocolError("invalid_control_kind")
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise InferenceProtocolError("invalid_control_payload")
    try:
        payload = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise InferenceProtocolError("invalid_control_payload") from None
    return encode_frame(InferenceFrame(kind, stream_id, payload))


def decode_control(frame: InferenceFrame) -> dict[str, object]:
    if not isinstance(frame, InferenceFrame) or frame.kind not in (
        FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR,
    ):
        raise InferenceProtocolError("not_a_control_frame")
    return _decode_control_payload(frame.payload)
