"""Trusted in-process invocation service for the credential broker.

This composes persisted execution binding with the immutable dispatcher. It is
not an IPC listener and does not authenticate a process; only an authenticated
orchestrator-side bridge may call it.
"""
from __future__ import annotations

from core.credentials.broker_context import (
    BrokerExecutionContextError,
    PersistedBrokerExecutionContextFactory,
)
from core.credentials.broker_dispatch import (
    BrokerDispatcher,
    BrokerOperationRegistration,
    BrokerOperationRegistry,
)
from core.credentials.broker_protocol import BrokerRequest, BrokerResponse


class BrokerInvocationService:
    """Bind each request to current persisted execution state before dispatch."""

    __slots__ = ("_context_factory", "_dispatcher", "_sealed")

    def __init__(
        self,
        *,
        context_factory: PersistedBrokerExecutionContextFactory,
        dispatcher: BrokerDispatcher,
    ) -> None:
        if not isinstance(
            context_factory, PersistedBrokerExecutionContextFactory
        ):
            raise TypeError("A trusted persisted execution-context factory is required.")
        if not isinstance(dispatcher, BrokerDispatcher):
            raise TypeError("A trusted immutable broker dispatcher is required.")
        object.__setattr__(self, "_context_factory", context_factory)
        object.__setattr__(self, "_dispatcher", dispatcher)
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Broker invocation service is immutable.")
        object.__setattr__(self, name, value)

    def invoke(
        self,
        request: BrokerRequest,
        *,
        task_id: str,
        attempt_id: str,
    ) -> BrokerResponse:
        """Dispatch only after current task/attempt identity is established.

        Task and attempt IDs are selectors, not identity assertions. All
        execution, project, role, harness, and requester identity is supplied
        by the trusted context factory and its composition-time service ID.
        """
        if not isinstance(request, BrokerRequest):
            raise TypeError("request must be a validated BrokerRequest.")
        try:
            context = self._context_factory.build(
                task_id=task_id,
                attempt_id=attempt_id,
            )
        except BrokerExecutionContextError:
            return BrokerResponse(
                request_id=request.request_id,
                outcome="error",
                error_code="execution_context_unavailable",
            )
        return self._dispatcher.dispatch(request, context=context)


def create_broker_invocation_service(
    *,
    repository,
    registrations,
    requester_id: str,
    requester_kind: str = "system",
) -> BrokerInvocationService:
    """Compose one immutable broker service from deployment-owned operations.

    The repository supplies current task/attempt snapshots. Operation
    registrations and handlers are supplied by trusted application
    configuration; no model-controlled payload can register or replace them.
    """
    context_factory = PersistedBrokerExecutionContextFactory(
        repository=repository,
        requester_id=requester_id,
        requester_kind=requester_kind,
    )
    registry = BrokerOperationRegistry(registrations)
    dispatcher = BrokerDispatcher(registry)
    return BrokerInvocationService(
        context_factory=context_factory,
        dispatcher=dispatcher,
    )
