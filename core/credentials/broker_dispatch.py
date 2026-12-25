"""Immutable trusted operation registry and transport-independent dispatcher.

Only application-composed code may construct a registry. The dispatcher accepts
trusted execution context separately from the wire request; it never derives
identity or authorization context from model-controlled arguments.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Iterable, Mapping, Protocol

from core.credentials.broker_context import BrokerExecutionContext
from core.credentials.broker_protocol import (
    BrokerRequest,
    BrokerResponse,
    BrokerProtocolError,
)

_OPERATION_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,127}$")


class BrokerOperationHandler(Protocol):
    """Trusted operation implementation; implementations own their validation."""

    def execute(
        self,
        arguments: Mapping[str, object],
        *,
        context: BrokerExecutionContext,
    ) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class BrokerOperationRegistration:
    operation_id: str
    handler: BrokerOperationHandler

    def __post_init__(self) -> None:
        if (
            not isinstance(self.operation_id, str)
            or not _OPERATION_ID_RE.fullmatch(self.operation_id)
        ):
            raise ValueError("Invalid broker operation ID.")
        if not callable(getattr(self.handler, "execute", None)):
            raise ValueError("Broker operation handler must implement execute().")


class BrokerOperationRegistry:
    """Immutable operation map assembled by trusted application composition."""

    __slots__ = ("_operations", "_sealed")

    def __init__(self, registrations: Iterable[BrokerOperationRegistration]) -> None:
        operations: dict[str, BrokerOperationHandler] = {}
        for registration in registrations:
            if not isinstance(registration, BrokerOperationRegistration):
                raise ValueError("Invalid broker operation registration.")
            if registration.operation_id in operations:
                raise ValueError("Duplicate broker operation ID.")
            operations[registration.operation_id] = registration.handler
        object.__setattr__(self, "_operations", MappingProxyType(operations))
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Broker operation registry is immutable.")
        object.__setattr__(self, name, value)

    def resolve(self, operation_id: str) -> BrokerOperationHandler | None:
        if not isinstance(operation_id, str):
            return None
        return self._operations.get(operation_id)

    @property
    def operation_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._operations))


class BrokerDispatcher:
    """Dispatch validated protocol requests through trusted registrations."""

    __slots__ = ("_registry", "_sealed")

    def __init__(self, registry: BrokerOperationRegistry) -> None:
        if not isinstance(registry, BrokerOperationRegistry):
            raise ValueError("A trusted immutable broker registry is required.")
        object.__setattr__(self, "_registry", registry)
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Broker dispatcher is immutable.")
        object.__setattr__(self, name, value)

    def dispatch(
        self,
        request: BrokerRequest,
        *,
        context: BrokerExecutionContext,
    ) -> BrokerResponse:
        if not isinstance(request, BrokerRequest):
            raise BrokerProtocolError("invalid_message")
        if not isinstance(context, BrokerExecutionContext):
            raise BrokerProtocolError("invalid_execution_context")

        handler = self._registry.resolve(request.operation_id)
        if handler is None:
            return BrokerResponse(
                request_id=request.request_id,
                outcome="error",
                error_code="operation_not_registered",
            )

        try:
            result = handler.execute(request.arguments, context=context)
        except Exception:
            # Handler failures are distinct from invalid values returned by a
            # handler. Never serialize exception text, reprs, tracebacks, or
            # provider data.
            return BrokerResponse(
                request_id=request.request_id,
                outcome="error",
                error_code="operation_failed",
            )

        try:
            if not isinstance(result, Mapping) or not all(
                isinstance(key, str) for key in result
            ):
                raise BrokerProtocolError("invalid_operation_result")
            # BrokerResponse performs JSON-shape and finite-number validation.
            return BrokerResponse(
                request_id=request.request_id,
                outcome="success",
                result=result,
            )
        except Exception:
            # Invalid or unrepresentable handler output must never be returned.
            return BrokerResponse(
                request_id=request.request_id,
                outcome="error",
                error_code="invalid_operation_result",
            )
