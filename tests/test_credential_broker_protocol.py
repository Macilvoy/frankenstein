from __future__ import annotations

import json
from uuid import uuid4

import pytest

from core.credentials.broker_protocol import (
    MAX_REQUEST_FRAME_BYTES,
    MAX_RESPONSE_FRAME_BYTES,
    BrokerProtocolError,
    BrokerRequest,
    BrokerResponse,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
)


def request(**overrides):
    values = {
        "request_id": str(uuid4()),
        "operation_id": "github.repository.read_metadata.v1",
        "arguments": {},
    }
    values.update(overrides)
    return BrokerRequest(**values)


def test_request_round_trip_and_exact_envelope():
    original = request(arguments={"filters": ["private", "archived"], "limit": 3})
    encoded = encode_request(original)
    decoded = decode_request(encoded)

    assert decoded == original
    assert set(json.loads(encoded)) == {
        "version", "request_id", "operation_id", "arguments"
    }


def test_response_success_and_error_round_trip():
    success = BrokerResponse(
        request_id=str(uuid4()),
        outcome="success",
        result={"repository_id": 42, "private": True},
    )
    failure = BrokerResponse(
        request_id=str(uuid4()),
        outcome="error",
        error_code="operation_denied",
    )

    assert decode_response(encode_response(success)) == success
    assert decode_response(encode_response(failure)) == failure


@pytest.mark.parametrize("frame", [
    b'{"version":1,"version":1,"request_id":"00000000-0000-4000-8000-000000000000","operation_id":"github.repository.read_metadata.v1","arguments":{}}',
    b'{"version":1,"request_id":"00000000-0000-4000-8000-000000000000","operation_id":"github.repository.read_metadata.v1","arguments":{"x":1,"x":2}}',
])
def test_duplicate_json_keys_are_rejected(frame):
    with pytest.raises(BrokerProtocolError) as exc:
        decode_request(frame)
    assert exc.value.code == "duplicate_json_field"


def test_unknown_request_fields_are_rejected():
    frame = json.dumps({
        "version": 1,
        "request_id": str(uuid4()),
        "operation_id": "github.repository.read_metadata.v1",
        "arguments": {},
        "execution_id": "caller-controlled",
    }).encode()

    with pytest.raises(BrokerProtocolError, match="invalid_message"):
        decode_request(frame)


def test_protocol_version_is_exact_and_boolean_is_not_an_integer_version():
    value = request()
    payload = json.loads(encode_request(value))
    payload["version"] = True

    with pytest.raises(BrokerProtocolError, match="unsupported_version"):
        decode_request(json.dumps(payload).encode())


def test_protocol_version_rejects_float_equivalents():
    value = request()
    payload = json.loads(encode_request(value))
    payload["version"] = 1.0

    with pytest.raises(BrokerProtocolError, match="unsupported_version"):
        decode_request(json.dumps(payload).encode())


def test_non_finite_numbers_and_non_json_objects_are_rejected():
    with pytest.raises(BrokerProtocolError, match="invalid_json_value"):
        request(arguments={"number": float("nan")})
    with pytest.raises(BrokerProtocolError, match="invalid_json_value"):
        request(arguments={"object": object()})


def test_excessive_json_nesting_is_rejected_without_parser_escape():
    frame = b"[" * 2000 + b"0" + b"]" * 2000
    with pytest.raises(BrokerProtocolError):
        decode_request(frame)


def test_invalid_utf8_and_non_json_constants_are_rejected():
    with pytest.raises(BrokerProtocolError, match="invalid_json"):
        decode_request(b"\xff")
    with pytest.raises(BrokerProtocolError, match="invalid_json"):
        decode_request(
            b'{"version":1,"request_id":"00000000-0000-4000-8000-000000000000","operation_id":"github.repository.read_metadata.v1","arguments":{"x":NaN}}'
        )


def test_request_and_response_frame_limits_are_enforced():
    with pytest.raises(BrokerProtocolError, match="frame_too_large"):
        encode_request(request(arguments={"payload": "x" * MAX_REQUEST_FRAME_BYTES}))
    with pytest.raises(BrokerProtocolError, match="frame_too_large"):
        encode_response(BrokerResponse(
            request_id=str(uuid4()),
            outcome="success",
            result={"payload": "x" * MAX_RESPONSE_FRAME_BYTES},
        ))


@pytest.mark.parametrize("response", [
    {"version": 1, "request_id": str(uuid4()), "outcome": "success", "result": {}, "error_code": "bad"},
    {"version": 1, "request_id": str(uuid4()), "outcome": "error", "error_code": "bad", "result": {}},
    {"version": 1, "request_id": str(uuid4()), "outcome": "success", "result": [],},
])
def test_malformed_response_shapes_are_rejected(response):
    with pytest.raises(BrokerProtocolError):
        decode_response(json.dumps(response).encode())


def test_request_context_cannot_be_smuggled_in_as_a_known_field():
    payload = {
        "version": 1,
        "request_id": str(uuid4()),
        "operation_id": "github.repository.read_metadata.v1",
        "arguments": {"project_id": "untrusted"},
    }
    decoded = decode_request(json.dumps(payload).encode())
    assert decoded.arguments == {"project_id": "untrusted"}
    # The protocol carries no execution/project/requester identity fields.
    assert "project_id" not in json.loads(encode_request(decoded))


def test_request_ids_and_operation_ids_are_validated():
    with pytest.raises(BrokerProtocolError, match="invalid_request_id"):
        request(request_id="not-a-uuid")
    with pytest.raises(BrokerProtocolError, match="invalid_operation_id"):
        request(operation_id="https://example.com")
