from __future__ import annotations

from types import MappingProxyType
from uuid import uuid4

import pytest

from core.credentials.broker_dispatch import (
    BrokerDispatcher,
    BrokerOperationRegistration,
    BrokerOperationRegistry,
)
from core.credentials.broker_context import BrokerExecutionContext
from core.credentials.broker_protocol import BrokerProtocolError, BrokerRequest


OPERATION_ID = "github.repository.read_metadata.v1"


def context(**overrides):
    values = {
        "execution_id": "execution-1",
        "task_id": "task-1",
        "role": "researcher",
        "harness": "codex",
        "requester_id": "requester-1",
        "requester_kind": "agent",
        "project_id": "project-1",
    }
    values.update(overrides)
    return BrokerExecutionContext(**values)


def request(operation_id=OPERATION_ID, arguments=None):
    return BrokerRequest(
        request_id=str(uuid4()),
        operation_id=operation_id,
        arguments={} if arguments is None else arguments,
    )


_DEFAULT_RESULT = object()


class RecordingHandler:
    def __init__(self, result=_DEFAULT_RESULT, error=None):
        self.result = {"ok": True} if result is _DEFAULT_RESULT else result
        self.error = error
        self.calls = []

    def execute(self, arguments, *, context):
        self.calls.append((dict(arguments), context))
        if self.error is not None:
            raise self.error
        return self.result


def registry_for(handler):
    return BrokerOperationRegistry([
        BrokerOperationRegistration(OPERATION_ID, handler)
    ])


def test_registry_is_immutable_and_exposes_only_registered_ids():
    handler = RecordingHandler()
    registrations = [
        BrokerOperationRegistration(OPERATION_ID, handler)
    ]
    registry = BrokerOperationRegistry(registrations)
    registrations.clear()

    assert registry.operation_ids == (OPERATION_ID,)
    assert registry.resolve(OPERATION_ID) is handler
    assert registry.resolve("github.repository.write.v1") is None

    with pytest.raises(AttributeError, match="immutable"):
        registry._operations = MappingProxyType({})


def test_registry_rejects_duplicate_and_untrusted_registrations():
    handler = RecordingHandler()
    registration = BrokerOperationRegistration(OPERATION_ID, handler)

    with pytest.raises(ValueError, match="Duplicate"):
        BrokerOperationRegistry([registration, registration])
    with pytest.raises(ValueError, match="Invalid broker operation ID"):
        BrokerOperationRegistration("../arbitrary", handler)
    with pytest.raises(ValueError, match="implement execute"):
        BrokerOperationRegistration(OPERATION_ID, object())


def test_dispatch_passes_only_arguments_and_separate_trusted_context():
    handler = RecordingHandler({"repository_id": 123})
    dispatcher = BrokerDispatcher(registry_for(handler))
    with pytest.raises(AttributeError, match="immutable"):
        dispatcher._registry = BrokerOperationRegistry([])
    trusted_context = context()
    wire_request = request(arguments={"filter": "ignored-by-handler"})

    response = dispatcher.dispatch(wire_request, context=trusted_context)

    assert response.request_id == wire_request.request_id
    assert response.outcome == "success"
    assert response.result == {"repository_id": 123}
    assert handler.calls == [({"filter": "ignored-by-handler"}, trusted_context)]


def test_dispatch_does_not_accept_context_from_request_arguments():
    handler = RecordingHandler()
    dispatcher = BrokerDispatcher(registry_for(handler))
    trusted_context = context(project_id="trusted-project")
    wire_request = request(arguments={
        "project_id": "attacker-project",
        "execution_id": "attacker-execution",
        "requester_id": "attacker",
        "harness": "attacker-harness",
    })

    response = dispatcher.dispatch(wire_request, context=trusted_context)

    assert response.outcome == "success"
    assert handler.calls[0][1] is trusted_context
    assert handler.calls[0][1].project_id == "trusted-project"
    assert handler.calls[0][0]["project_id"] == "attacker-project"


def test_unknown_operation_returns_stable_error_without_handler_call():
    handler = RecordingHandler()
    dispatcher = BrokerDispatcher(registry_for(handler))
    wire_request = request(operation_id="github.repository.unknown.v1")

    response = dispatcher.dispatch(wire_request, context=context())

    assert response.request_id == wire_request.request_id
    assert response.outcome == "error"
    assert response.error_code == "operation_not_registered"
    assert handler.calls == []


def test_handler_exception_is_sanitized_and_does_not_leak_message():
    handler = RecordingHandler(error=RuntimeError("Bearer super-secret-token"))
    dispatcher = BrokerDispatcher(registry_for(handler))

    response = dispatcher.dispatch(request(), context=context())

    assert response.outcome == "error"
    assert response.error_code == "operation_failed"
    assert "super-secret-token" not in repr(response)


def test_handler_protocol_exception_is_still_a_handler_failure():
    handler = RecordingHandler(error=BrokerProtocolError("invalid_json"))
    dispatcher = BrokerDispatcher(registry_for(handler))

    response = dispatcher.dispatch(request(), context=context())

    assert response.outcome == "error"
    assert response.error_code == "operation_failed"


@pytest.mark.parametrize("result", [
    None,
    ["not", "an", "object"],
    {"bad": object()},
    {"bad": float("nan")},
])
def test_invalid_handler_results_fail_closed(result):
    handler = RecordingHandler(result=result)
    dispatcher = BrokerDispatcher(registry_for(handler))

    response = dispatcher.dispatch(request(), context=context())

    assert response.outcome == "error"
    assert response.error_code == "invalid_operation_result"


def test_invalid_or_untrusted_context_is_rejected_before_handler():
    handler = RecordingHandler()
    dispatcher = BrokerDispatcher(registry_for(handler))

    with pytest.raises(BrokerProtocolError, match="invalid_execution_context"):
        dispatcher.dispatch(request(), context=object())

    assert handler.calls == []
