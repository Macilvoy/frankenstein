from __future__ import annotations

from dataclasses import dataclass, field
import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from core.control.contracts import ControlError, ControlOperation
from core.control.store import (
    ControlOperationConflict,
    ControlOperationNotFound,
    PostgresControlStore,
)


@dataclass(frozen=True)
class ControlOperationResolution:
    """Authoritative observation of an interrupted operation's external outcome."""

    state: str
    evidence_reference: str
    result: Mapping[str, Any] = field(default_factory=dict)
    error: ControlError | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if self.state not in {"succeeded", "failed"}:
            raise ValueError("Reconciliation must resolve to succeeded or failed.")
        if (
            not isinstance(self.evidence_reference, str)
            or not self.evidence_reference.strip()
            or self.evidence_reference != self.evidence_reference.strip()
            or len(self.evidence_reference) > 512
            or any(ord(character) < 32 for character in self.evidence_reference)
        ):
            raise ValueError("A valid evidence reference of at most 512 characters is required.")
        if not isinstance(self.result, Mapping):
            raise TypeError("Reconciliation result must be a mapping.")
        try:
            json.dumps(dict(self.result), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("Reconciliation result must contain JSON-safe values.") from exc
        if self.state == "failed" and not isinstance(self.error, ControlError):
            raise ValueError("A failed reconciliation requires a structured error.")
        if self.state == "succeeded" and self.error is not None:
            raise ValueError("A successful reconciliation cannot contain an error.")
        if self.state == "failed" and self.result:
            raise ValueError("A failed reconciliation cannot contain success result data.")
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise ValueError("Reconciliation observation time must be timezone-aware.")


OutcomeResolver = Callable[[ControlOperation], ControlOperationResolution]


class ControlOperationReconciler:
    """Resolve interrupted running operations from domain-authoritative evidence.

    This component never invokes the original command or retries a side effect.
    The injected resolver must inspect the owning subsystem and return a
    conclusive succeeded/failed observation, or raise if the outcome is unknown.
    """

    def __init__(
        self, store: PostgresControlStore, *, outcome_resolver: OutcomeResolver,
    ) -> None:
        if not isinstance(store, PostgresControlStore):
            raise TypeError("A PostgresControlStore is required.")
        if not callable(outcome_resolver):
            raise TypeError("An authoritative outcome resolver is required.")
        self.store = store
        self.outcome_resolver = outcome_resolver

    def reconcile(self, operation_id: str) -> ControlOperation:
        operation = self.store.get_operation(operation_id)
        if operation.state != "running":
            raise ControlOperationConflict(
                "Only running operations with an uncertain outcome can be reconciled."
            )
        resolution = self.outcome_resolver(operation)
        if not isinstance(resolution, ControlOperationResolution):
            raise TypeError("The outcome resolver returned an invalid resolution.")
        event_id = f"evt-{uuid4().hex}"
        return self.store.transition_operation(
            operation_id,
            target_state=resolution.state,
            event_id=event_id,
            result=resolution.result if resolution.state == "succeeded" else None,
            error=resolution.error,
            expected_version=operation.version,
            event_payload={
                "reconciled": True,
                "evidence_reference": resolution.evidence_reference,
                "observed_at": resolution.observed_at.isoformat(),
            },
        )
