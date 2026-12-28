"""Per-stream sequencing and aggregate bounds for inference IPC frames."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from uuid import UUID

from core.inference_ipc_protocol import FrameKind, InferenceFrame, InferenceProtocolError


class StreamState(Enum):
    NEW = auto()
    REQUEST_OPEN = auto()
    REQUEST_COMPLETE = auto()
    RESPONSE_OPEN = auto()
    COMPLETE = auto()
    CANCELLED = auto()
    FAILED = auto()


@dataclass(slots=True)
class InferenceStreamValidator:
    """Validate one request/response stream and enforce aggregate byte budgets.

    A validator is deliberately scoped to one stream ID. Multiplexing belongs
    to the transport dispatcher, which must maintain one validator per stream.
    """

    stream_id: UUID
    max_request_bytes: int = 16 * 1024 * 1024
    max_response_bytes: int = 64 * 1024 * 1024
    state: StreamState = field(init=False, default=StreamState.NEW)
    request_bytes: int = field(init=False, default=0)
    response_bytes: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        if not isinstance(self.stream_id, UUID):
            raise TypeError("stream_id must be a UUID")
        for name, value in (
            ("max_request_bytes", self.max_request_bytes),
            ("max_response_bytes", self.max_response_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.state = StreamState.NEW
        self.request_bytes = 0
        self.response_bytes = 0

    def accept(self, frame: InferenceFrame) -> StreamState:
        if not isinstance(frame, InferenceFrame):
            raise TypeError("frame must be an InferenceFrame")
        if frame.stream_id != self.stream_id:
            raise InferenceProtocolError("stream_id_mismatch")
        if self.state in (StreamState.COMPLETE, StreamState.CANCELLED, StreamState.FAILED):
            raise InferenceProtocolError("stream_already_terminal")

        kind = frame.kind
        if kind is FrameKind.REQUEST_START and self.state is StreamState.NEW:
            self.state = StreamState.REQUEST_OPEN
        elif kind is FrameKind.REQUEST_DATA and self.state is StreamState.REQUEST_OPEN:
            self.request_bytes += len(frame.payload)
            if self.request_bytes > self.max_request_bytes:
                self.state = StreamState.FAILED
                raise InferenceProtocolError("request_budget_exceeded")
        elif kind is FrameKind.REQUEST_END and self.state is StreamState.REQUEST_OPEN:
            self.state = StreamState.REQUEST_COMPLETE
        elif kind is FrameKind.RESPONSE_START and self.state is StreamState.REQUEST_COMPLETE:
            self.state = StreamState.RESPONSE_OPEN
        elif kind is FrameKind.RESPONSE_DATA and self.state is StreamState.RESPONSE_OPEN:
            self.response_bytes += len(frame.payload)
            if self.response_bytes > self.max_response_bytes:
                self.state = StreamState.FAILED
                raise InferenceProtocolError("response_budget_exceeded")
        elif kind is FrameKind.RESPONSE_END and self.state is StreamState.RESPONSE_OPEN:
            self.state = StreamState.COMPLETE
        elif kind is FrameKind.CANCEL and self.state is not StreamState.NEW:
            self.state = StreamState.CANCELLED
        elif kind is FrameKind.ERROR and self.state in (
            StreamState.REQUEST_COMPLETE, StreamState.RESPONSE_OPEN,
        ):
            self.state = StreamState.FAILED
        else:
            raise InferenceProtocolError("invalid_stream_transition")
        return self.state
