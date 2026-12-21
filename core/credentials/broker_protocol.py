"""Strict, transport-independent protocol for the trusted credential broker.

This module defines message framing only. It does not create a listener,
authenticate a peer, establish execution identity, or authorize operations.
Those responsibilities belong to the trusted Windows IPC bridge.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID

PROTOCOL_VERSION = 1
MAX_REQUEST_FRAME_BYTES = 16 * 1024
MAX_RESPONSE_FRAME_BYTES = 64 * 1024

_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_OPERATION_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


class BrokerProtocolError(ValueError):
    """Safe protocol failure; never includes untrusted frame contents."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class BrokerRequest:
    request_id: str
    operation_id: str
    arguments: Mapping[str, Any]
    version: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        _validate_version(self.version)
        _validate_request_id(self.request_id)
        _validate_operation_id(self.operation_id)
        if not isinstance(self.arguments, Mapping) or not all(
            isinstance(key, str) for key in self.arguments
        ):
            raise BrokerProtocolError("invalid_arguments")
        # Detach the envelope from caller-owned top-level mappings.
        object.__setattr__(self, "arguments", dict(self.arguments))
        _validate_json_value(self.arguments)


@dataclass(frozen=True, slots=True)
class BrokerResponse:
    request_id: str
    outcome: str
    result: Mapping[str, Any] | None = None
    error_code: str | None = None
    version: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        _validate_version(self.version)
        _validate_request_id(self.request_id)
        if self.outcome == "success":
            if self.result is None or self.error_code is not None:
                raise BrokerProtocolError("invalid_response")
            if not isinstance(self.result, Mapping) or not all(
                isinstance(key, str) for key in self.result
            ):
                raise BrokerProtocolError("invalid_response")
            object.__setattr__(self, "result", dict(self.result))
            _validate_json_value(self.result)
        elif self.outcome == "error":
            if self.result is not None or not isinstance(self.error_code, str):
                raise BrokerProtocolError("invalid_response")
            if not _ERROR_CODE_RE.fullmatch(self.error_code):
                raise BrokerProtocolError("invalid_response")
        else:
            raise BrokerProtocolError("invalid_response")


def _validate_version(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value != PROTOCOL_VERSION:
        raise BrokerProtocolError("unsupported_version")


def _validate_request_id(value: object) -> None:
    if not isinstance(value, str) or not _REQUEST_ID_RE.fullmatch(value):
        raise BrokerProtocolError("invalid_request_id")
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise BrokerProtocolError("invalid_request_id") from None


def _validate_operation_id(value: object) -> None:
    if not isinstance(value, str) or not _OPERATION_ID_RE.fullmatch(value):
        raise BrokerProtocolError("invalid_operation_id")


def _validate_json_value(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise BrokerProtocolError("invalid_json_value")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BrokerProtocolError("invalid_json_value")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item, depth + 1)
        return
    if isinstance(value, tuple):
        for item in value:
            _validate_json_value(item, depth + 1)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise BrokerProtocolError("invalid_json_value")
            _validate_json_value(item, depth + 1)
        return
    raise BrokerProtocolError("invalid_json_value")


def _encode(payload: dict[str, object], limit: int) -> bytes:
    try:
        frame = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeError):
        raise BrokerProtocolError("invalid_json_value") from None
    if len(frame) > limit:
        raise BrokerProtocolError("frame_too_large")
    return frame


def _reject_constant(value: str) -> None:
    raise BrokerProtocolError("invalid_json")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BrokerProtocolError("duplicate_json_field")
        result[key] = value
    return result


def _decode(frame: bytes, limit: int) -> dict[str, object]:
    if not isinstance(frame, bytes):
        raise BrokerProtocolError("invalid_frame")
    if not frame or len(frame) > limit:
        raise BrokerProtocolError("frame_too_large" if frame else "invalid_frame")
    try:
        decoded = frame.decode("utf-8", errors="strict")
        payload = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except BrokerProtocolError:
        raise
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError, RecursionError):
        raise BrokerProtocolError("invalid_json") from None
    if not isinstance(payload, dict):
        raise BrokerProtocolError("invalid_message")
    return payload


def encode_request(request: BrokerRequest) -> bytes:
    if not isinstance(request, BrokerRequest):
        raise TypeError("request must be a BrokerRequest")
    return _encode(
        {
            "version": request.version,
            "request_id": request.request_id,
            "operation_id": request.operation_id,
            "arguments": dict(request.arguments),
        },
        MAX_REQUEST_FRAME_BYTES,
    )


def decode_request(frame: bytes) -> BrokerRequest:
    payload = _decode(frame, MAX_REQUEST_FRAME_BYTES)
    if set(payload) != {"version", "request_id", "operation_id", "arguments"}:
        raise BrokerProtocolError("invalid_message")
    if not isinstance(payload["arguments"], dict):
        raise BrokerProtocolError("invalid_arguments")
    try:
        return BrokerRequest(
            version=payload["version"],
            request_id=payload["request_id"],
            operation_id=payload["operation_id"],
            arguments=payload["arguments"],
        )
    except BrokerProtocolError:
        raise
    except (TypeError, ValueError):
        raise BrokerProtocolError("invalid_message") from None


def encode_response(response: BrokerResponse) -> bytes:
    if not isinstance(response, BrokerResponse):
        raise TypeError("response must be a BrokerResponse")
    if response.outcome == "success":
        payload = {
            "version": response.version,
            "request_id": response.request_id,
            "outcome": "success",
            "result": dict(response.result or {}),
        }
    else:
        payload = {
            "version": response.version,
            "request_id": response.request_id,
            "outcome": "error",
            "error_code": response.error_code,
        }
    return _encode(payload, MAX_RESPONSE_FRAME_BYTES)


def decode_response(frame: bytes) -> BrokerResponse:
    payload = _decode(frame, MAX_RESPONSE_FRAME_BYTES)
    common = {"version", "request_id", "outcome"}
    if payload.get("outcome") == "success":
        if set(payload) != common | {"result"} or not isinstance(payload["result"], dict):
            raise BrokerProtocolError("invalid_message")
        try:
            return BrokerResponse(
                version=payload["version"],
                request_id=payload["request_id"],
                outcome="success",
                result=payload["result"],
            )
        except BrokerProtocolError:
            raise
        except (TypeError, ValueError):
            raise BrokerProtocolError("invalid_message") from None
    if payload.get("outcome") == "error":
        if set(payload) != common | {"error_code"}:
            raise BrokerProtocolError("invalid_message")
        try:
            return BrokerResponse(
                version=payload["version"],
                request_id=payload["request_id"],
                outcome="error",
                error_code=payload["error_code"],
            )
        except BrokerProtocolError:
            raise
        except (TypeError, ValueError):
            raise BrokerProtocolError("invalid_message") from None
    raise BrokerProtocolError("invalid_message")
