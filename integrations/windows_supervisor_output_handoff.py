"""Durable output handoff from a detached supervisor to a harness adapter.

The consumer advances its cursor only after the adapter's persistence callback
confirms the batch is durable. Terminal acknowledgement is deliberately last.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from integrations.windows_supervisor_client import (
    SupervisorOutputBatch,
    WindowsSupervisorExecutionClient,
)


class WindowsSupervisorOutputHandoffError(RuntimeError):
    """The remote output stream could not be safely handed to the adapter."""


@dataclass(frozen=True, slots=True)
class SupervisorDrainResult:
    next_sequence: int
    state: str
    output_terminal: bool
    acknowledged: bool


class WindowsSupervisorOutputHandoff:
    """Drain bounded output batches with persist-before-ack ordering.

    The callback must synchronously persist the supplied redacted bytes and
    return exactly True. It receives the sequence boundary so implementations
    can make their own persistence idempotent across worker restarts.
    """

    def __init__(
        self,
        client: WindowsSupervisorExecutionClient,
        *,
        persist_batch: Callable[[bytes, int], bool],
        after_sequence: int = 0,
        max_bytes: int | None = None,
    ) -> None:
        if client is None or not callable(persist_batch):
            raise TypeError("client and persist_batch callback are required.")
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer.")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
            raise ValueError("max_bytes must be a positive integer.")
        self._client = client
        self._persist_batch = persist_batch
        self._next_sequence = after_sequence
        self._max_bytes = max_bytes
        self._acknowledged = False

    def acknowledge_terminal(self) -> None:
        if not self._acknowledged:
            self._client.acknowledge_terminal()
            self._acknowledged = True

    @property
    def next_sequence(self) -> int:
        return self._next_sequence

    def drain_once(self, *, acknowledge_terminal: bool = True) -> SupervisorDrainResult:
        status = self._client.status()
        if status.state == "uncertain":
            raise WindowsSupervisorOutputHandoffError(
                "Supervisor execution is uncertain; output cannot be finalized."
            )
        kwargs = {}
        if self._max_bytes is not None:
            kwargs["max_bytes"] = self._max_bytes
        batch: SupervisorOutputBatch = self._client.read_output(
            self._next_sequence, **kwargs,
        )
        if batch.after_sequence != self._next_sequence:
            raise WindowsSupervisorOutputHandoffError(
                "Supervisor output cursor does not match the requested sequence."
            )
        if batch.through_sequence < self._next_sequence:
            raise WindowsSupervisorOutputHandoffError(
                "Supervisor output sequence moved backwards."
            )
        if batch.payload and batch.through_sequence == self._next_sequence:
            raise WindowsSupervisorOutputHandoffError(
                "Supervisor returned bytes without advancing the output sequence."
            )
        if batch.payload:
            try:
                persisted = self._persist_batch(batch.payload, batch.through_sequence)
            except Exception as exc:
                raise WindowsSupervisorOutputHandoffError(
                    "Adapter output persistence failed; terminal acknowledgement withheld."
                ) from exc
            if persisted is not True:
                raise WindowsSupervisorOutputHandoffError(
                    "Adapter did not confirm durable output persistence."
                )
        self._next_sequence = batch.through_sequence

        acknowledged = False
        if status.state == "terminal":
            if not batch.terminal:
                raise WindowsSupervisorOutputHandoffError(
                    "Supervisor is terminal but its output capture is not finalized."
                )
            if acknowledge_terminal and not self._acknowledged:
                self.acknowledge_terminal()
                acknowledged = True
        return SupervisorDrainResult(
            next_sequence=self._next_sequence,
            state=status.state,
            output_terminal=batch.terminal,
            acknowledged=acknowledged,
        )
