import base64
import json

import pytest

from integrations.windows_process_supervision import SupervisorRequest
from integrations.windows_supervisor_client import (
    WindowsSupervisorClientError,
    WindowsSupervisorExecutionClient,
)


ENDPOINT_ID = "a" * 32
EXECUTION_ID = "execution-123"
CAPABILITY = b"c" * 32


class FakePipeApi:
    def __init__(self, response):
        self.response = response
        self.sent = []
        self.closed = []

    def connect_client(self, name):
        self.name = name
        return 17

    def write_message(self, handle, payload):
        assert handle == 17
        self.sent.append(SupervisorRequest.from_json(payload))

    def read_message(self, handle):
        assert handle == 17
        return self.response

    def close(self, handle):
        self.closed.append(handle)


def client(api_factory):
    return WindowsSupervisorExecutionClient(
        endpoint_id=ENDPOINT_ID,
        execution_id=EXECUTION_ID,
        capability=CAPABILITY,
        api_factory=api_factory,
    )


def test_status_uses_authenticated_execution_scoped_request():
    api = FakePipeApi(
        b'{"state":"running","exit_code":null,"capture_sequence":4,"cancel_requested":false}'
    )
    result = client(lambda: api).status()

    assert result.state == "running"
    assert result.exit_code is None
    assert result.capture_sequence == 4
    assert result.cancel_requested is False
    assert api.name == rf"\\.\pipe\frankenstein-supervisor-{ENDPOINT_ID}"
    assert api.sent[0].operation == "status"
    assert api.sent[0].execution_id == EXECUTION_ID
    assert api.sent[0].capability == base64.urlsafe_b64encode(CAPABILITY).rstrip(b"=").decode()
    assert api.closed == [17]


def test_read_output_decodes_bounded_sequence_batch():
    payload = b"redacted output\n"
    response = json.dumps({
        "after_sequence": 2,
        "through_sequence": 3,
        "payload_base64": base64.b64encode(payload).decode(),
        "terminal": True,
    }).encode()
    api = FakePipeApi(response)

    result = client(lambda: api).read_output(2, max_bytes=1024)

    assert result.payload == payload
    assert result.after_sequence == 2
    assert result.through_sequence == 3
    assert result.terminal is True
    assert api.sent[0].operation == "read_output"
    assert api.sent[0].after_sequence == 2
    assert api.sent[0].max_bytes == 1024


def test_cancel_and_terminal_acknowledgement_are_separate_operations():
    apis = [
        FakePipeApi(b'{"cancel_requested":true,"state":"cancelling"}'),
        FakePipeApi(b'{"acknowledged":true}'),
    ]
    instance = client(lambda: apis.pop(0))

    assert instance.cancel() == {"cancel_requested": True, "state": "cancelling"}
    instance.acknowledge_terminal()


@pytest.mark.parametrize("response", [
    b'{"state":"running","exit_code":null,"capture_sequence":0,"cancel_requested":false,"extra":1}',
    b'{"state":"running","state":"terminal","exit_code":null,"capture_sequence":0,"cancel_requested":false}',
    b'{"state":"running","exit_code":false,"capture_sequence":0,"cancel_requested":false}',
    b'{"state":"unknown","exit_code":null,"capture_sequence":0,"cancel_requested":false}',
])
def test_status_rejects_malformed_or_ambiguous_responses(response):
    with pytest.raises(WindowsSupervisorClientError):
        client(lambda: FakePipeApi(response)).status()


@pytest.mark.parametrize("response", [
    b'{"after_sequence":1,"through_sequence":1,"payload_base64":"!!!!","terminal":false}',
    b'{"after_sequence":0,"through_sequence":0,"payload_base64":"eA==","terminal":false}',
    b'{"after_sequence":0,"through_sequence":-1,"payload_base64":"","terminal":false}',
    b'{"after_sequence":0,"through_sequence":0,"payload_base64":"","terminal":"false"}',
])
def test_read_output_rejects_invalid_sequence_and_payload(response):
    with pytest.raises(WindowsSupervisorClientError):
        client(lambda: FakePipeApi(response)).read_output(0, max_bytes=32)


def test_client_rejects_invalid_identity_and_capability():
    with pytest.raises(ValueError, match="endpoint_id"):
        WindowsSupervisorExecutionClient(
            endpoint_id="../bad", execution_id=EXECUTION_ID, capability=CAPABILITY,
        )
    with pytest.raises(ValueError, match="capability"):
        WindowsSupervisorExecutionClient(
            endpoint_id=ENDPOINT_ID, execution_id=EXECUTION_ID, capability=b"short",
        )


def test_output_request_enforces_protocol_bounds():
    instance = client(lambda: FakePipeApi(b"{}"))
    with pytest.raises(ValueError, match="after_sequence"):
        instance.read_output(-1)
    with pytest.raises(ValueError, match="max_bytes"):
        instance.read_output(0, max_bytes=0)


def test_terminal_acknowledgement_surfaces_bounded_supervisor_failure_stage():
    response = (
        b'{"acknowledged":false,"stage":"persist_terminal_ack",'
        b'"error_type":"SupervisorReconciliationError",'
        b'"error_code":"task_attempt_not_terminal"}'
    )
    with pytest.raises(
        WindowsSupervisorClientError,
        match=r"persist_terminal_ack \(SupervisorReconciliationError/task_attempt_not_terminal\)",
    ):
        client(lambda: FakePipeApi(response)).acknowledge_terminal()


def test_terminal_acknowledgement_accepts_safe_journal_stage_code():
    response = (
        b'{"acknowledged":false,"stage":"persist_terminal_ack",'
        b'"error_type":"WindowsSupervisorLifecycleError",'
        b'"error_code":"journal_discovery_failed"}'
    )
    with pytest.raises(
        WindowsSupervisorClientError,
        match=r"persist_terminal_ack \(WindowsSupervisorLifecycleError/journal_discovery_failed\)",
    ):
        client(lambda: FakePipeApi(response)).acknowledge_terminal()
