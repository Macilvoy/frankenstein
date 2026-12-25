"""Shared contracts for external model and harness integrations."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Mapping, Protocol, Sequence, TYPE_CHECKING

from .identity import validate_execution_id

if TYPE_CHECKING:
    from core.credentials.preparation import PreparedCredentialDelivery


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class EvidenceStatus(StrEnum):
    VERIFIED = "verified"
    DETECTED = "detected"
    CONFIGURED = "configured"
    INFERRED = "inferred"
    UNKNOWN = "unknown"


class AvailabilityStatus(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class ExecutionRecoveryCapability(StrEnum):
    """Explicitly verified recovery operations an adapter can perform."""

    LIVE_PROCESS_REATTACHMENT = "live_process_reattachment"
    TERMINAL_STATE_RECONCILIATION = "terminal_state_reconciliation"


@dataclass(frozen=True, slots=True)
class CapabilityEvidence:
    capability: str
    status: EvidenceStatus = EvidenceStatus.UNKNOWN
    source: str = ""
    observed_at: datetime | None = None
    details: str = ""

    def __post_init__(self) -> None:
        if not self.capability or not self.capability.strip():
            raise ValueError("Capability name cannot be empty")
        if self.observed_at is not None:
            if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
                raise ValueError("observed_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class HarnessDescriptor:
    identifier: str
    display_name: str
    version: str | None = None
    executable: str | None = None
    installation_detected: bool = False
    configuration_detected: bool = False
    availability: AvailabilityStatus = AvailabilityStatus.UNKNOWN
    capabilities: tuple[CapabilityEvidence, ...] = ()
    diagnostic: str = ""
    inspected_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.identifier or self.identifier.strip() != self.identifier:
            raise ValueError("Harness identifier must be non-empty and trimmed")
        if self.inspected_at.tzinfo is None or self.inspected_at.utcoffset() is None:
            raise ValueError("inspected_at must be timezone-aware")
        names = [item.capability for item in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate capability evidence entries")


@dataclass(frozen=True, slots=True)
class ModelDescriptor:
    identifier: str
    provider: str
    display_name: str = ""
    context_window: int | None = None
    max_output_tokens: int | None = None
    local: bool | None = None
    capabilities: tuple[CapabilityEvidence, ...] = ()

    def __post_init__(self) -> None:
        if not self.identifier.strip() or not self.provider.strip():
            raise ValueError("Model identifier and provider are required")
        if self.context_window is not None and self.context_window < 1:
            raise ValueError("context_window must be positive")
        if self.max_output_tokens is not None and self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")


@dataclass(frozen=True, slots=True)
class ExecutionCompatibility:
    harness_id: str
    model_id: str
    provider_id: str
    capabilities: tuple[CapabilityEvidence, ...] = ()
    compatible: bool | None = None
    diagnostic: str = ""

    def __post_init__(self) -> None:
        if not all(x.strip() for x in (
            self.harness_id, self.model_id, self.provider_id
        )):
            raise ValueError("Execution compatibility identifiers are required")


@dataclass(frozen=True, slots=True)
class HarnessInspection:
    descriptor: HarnessDescriptor
    availability: AvailabilityStatus
    inspected_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if self.inspected_at.tzinfo is None or self.inspected_at.utcoffset() is None:
            raise ValueError("inspected_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class HarnessExecutionRequest:
    task_id: str
    attempt_id: str
    role_id: str
    prompt: str
    context: Mapping[str, object] = field(default_factory=dict)
    model_id: str | None = None
    project_id: str | None = None
    checkout_id: str | None = None
    constraints: tuple[str, ...] = ()
    metadata: Mapping[str, str] = field(default_factory=dict)
    execution_id: str | None = None
    prepared_credentials: "PreparedCredentialDelivery | None" = None

    def __post_init__(self) -> None:
        for name in ("task_id", "attempt_id", "role_id"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} is required")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("prompt cannot be empty")
        if self.execution_id is not None:
            validate_execution_id(self.execution_id)
        if self.prepared_credentials is not None:
            from core.credentials.preparation import PreparedCredentialDelivery

            if not isinstance(self.prepared_credentials, PreparedCredentialDelivery):
                raise TypeError("prepared_credentials must be a PreparedCredentialDelivery")
            if (
                self.execution_id is None
                or self.prepared_credentials.execution_id != self.execution_id
            ):
                raise ValueError(
                    "Prepared credentials must match the request execution_id"
                )


@dataclass(frozen=True, slots=True)
class HarnessExecution:
    execution_id: str
    harness_id: str
    task_id: str
    attempt_id: str
    status: str
    started_at: datetime = field(default_factory=utc_now)
    native_session_id: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not all(x.strip() for x in (
            self.execution_id, self.harness_id, self.task_id,
            self.attempt_id, self.status
        )):
            raise ValueError("Execution identifiers and status are required")
        if self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class HarnessExecutionResult:
    execution_id: str
    status: str
    output: str = ""
    error_category: str | None = None
    diagnostic: str = ""
    finished_at: datetime = field(default_factory=utc_now)
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.execution_id.strip() or not self.status.strip():
            raise ValueError("execution_id and status are required")
        if self.finished_at.tzinfo is None or self.finished_at.utcoffset() is None:
            raise ValueError("finished_at must be timezone-aware")


class HarnessAdapter(Protocol):
    """Transport boundary; native harness agent loops remain external."""

    @property
    def identifier(self) -> str:
        ...

    @property
    def recovery_capabilities(self) -> frozenset[ExecutionRecoveryCapability]:
        ...

    def inspect(self) -> HarnessInspection:
        ...

    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        ...

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        ...

    def cancel(self, execution_id: str) -> None:
        ...


class HarnessExecutionProvider(Protocol):
    """Optional execution lifecycle provider injected behind a harness adapter.

    Providers may implement platform-specific process management, remote
    execution, persistence, and restoration. Harness adapters only translate
    native commands and payloads; the worker sees the common execution contract.
    """

    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        ...

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        ...

    def cancel(self, execution_id: str) -> None:
        ...


class ExecutionCompletionStore(Protocol):
    """Optional durable store for providers requiring post-finalization ACKs."""

    def persist_intent(self, task_id: str, attempt_id: str) -> bool:
        ...

    def has_terminal_ack(
        self, *, execution_id: str, task_id: str, attempt_id: str
    ) -> bool:
        ...

    def mark_acknowledged(self, execution_id: str) -> bool:
        ...


class HarnessAdapterError(RuntimeError):
    """Base error for harness adapter operations."""


class HarnessUnavailableError(HarnessAdapterError):
    """The harness is not available for a new execution."""


class HarnessExecutionError(HarnessAdapterError):
    """The harness could not start or retrieve an execution."""
