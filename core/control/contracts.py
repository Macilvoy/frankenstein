from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
from types import MappingProxyType
from typing import Any, Mapping


_NAME = re.compile(r"^[a-z][a-z0-9_.]{0,127}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _is_aware_datetime(value: Any) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _validate_json_value(value: Any, *, path: str = "payload") -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number.")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json_value(item, path=f"{path}[{index}]")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} object keys must be strings.")
            _validate_json_value(item, path=f"{path}.{key}")
        return
    raise TypeError(f"{path} contains a non-JSON value.")


def _snapshot_json_value(value: Any, *, path: str) -> Any:
    """Validate and detach JSON data in one traversal before exposing it."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number.")
        return value
    if isinstance(value, list):
        return tuple(
            _snapshot_json_value(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    if isinstance(value, Mapping):
        snapshot: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} object keys must be strings.")
            snapshot[key] = _snapshot_json_value(item, path=f"{path}.{key}")
        return MappingProxyType(snapshot)
    raise TypeError(f"{path} contains a non-JSON value.")


def _frozen_mapping(value: Mapping[str, Any], *, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping.")
    snapshot = _snapshot_json_value(value, path=label)
    if not isinstance(snapshot, Mapping):
        raise TypeError(f"{label} must be a mapping.")
    return snapshot


@dataclass(frozen=True)
class ControlCommand:
    """Transport-neutral command envelope accepted by the shared Control API."""

    command_id: str
    name: str
    actor: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    submitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not isinstance(self.command_id, str) or not _TOKEN.fullmatch(self.command_id):
            raise ValueError("Invalid control command identifier.")
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("Invalid control command name.")
        if not isinstance(self.actor, str) or not self.actor.strip() or self.actor != self.actor.strip():
            raise ValueError("Control command actor must be non-empty and trimmed.")
        if not _is_aware_datetime(self.submitted_at):
            raise ValueError("Control command timestamp must be timezone-aware.")
        object.__setattr__(self, "payload", _frozen_mapping(self.payload, label="payload"))


@dataclass(frozen=True)
class ControlError:
    """Stable, safe error contract shared by every interface."""

    code: str
    message: str
    retryable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not _NAME.fullmatch(self.code):
            raise ValueError("Invalid control error code.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Control error message is required.")
        if not isinstance(self.retryable, bool):
            raise TypeError("retryable must be a boolean.")


@dataclass(frozen=True)
class ControlResult:
    """Structured result for one command dispatch."""

    command_id: str
    success: bool
    data: Mapping[str, Any] = field(default_factory=dict)
    error: ControlError | None = None
    completed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not isinstance(self.command_id, str) or not _TOKEN.fullmatch(self.command_id):
            raise ValueError("Invalid control result command identifier.")
        if not isinstance(self.success, bool):
            raise TypeError("success must be a boolean.")
        if self.error is not None and not isinstance(self.error, ControlError):
            raise TypeError("Control result error must be a ControlError.")
        if self.success and self.error is not None:
            raise ValueError("Successful control results cannot contain an error.")
        if not self.success and self.error is None:
            raise ValueError("Failed control results require a structured error.")
        if not _is_aware_datetime(self.completed_at):
            raise ValueError("Control result timestamp must be timezone-aware.")
        object.__setattr__(self, "data", _frozen_mapping(self.data, label="data"))


@dataclass(frozen=True)
class ControlEvent:
    """Replay-friendly event envelope; sequence ownership belongs to its store."""

    event_id: str
    sequence: int
    event_type: str
    occurred_at: datetime
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not _TOKEN.fullmatch(self.event_id):
            raise ValueError("Invalid control event identifier.")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise ValueError("Control event sequence must be a positive integer.")
        if not isinstance(self.event_type, str) or not _NAME.fullmatch(self.event_type):
            raise ValueError("Invalid control event type.")
        if not _is_aware_datetime(self.occurred_at):
            raise ValueError("Control event timestamp must be timezone-aware.")
        object.__setattr__(self, "payload", _frozen_mapping(self.payload, label="payload"))


@dataclass(frozen=True)
class ControlOperation:
    """Snapshot contract for work that outlives a client connection."""

    operation_id: str
    operation_type: str
    state: str
    submitted_at: datetime
    progress_percent: float | None = None
    result: Mapping[str, Any] = field(default_factory=dict)
    error: ControlError | None = None
    version: int = 1
    request_context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("Operation version must be a positive integer.")
        if not isinstance(self.operation_id, str) or not _TOKEN.fullmatch(self.operation_id):
            raise ValueError("Invalid control operation identifier.")
        if not isinstance(self.operation_type, str) or not _NAME.fullmatch(self.operation_type):
            raise ValueError("Invalid control operation type.")
        if self.state not in {"queued", "running", "succeeded", "failed", "cancelled"}:
            raise ValueError("Invalid control operation state.")
        if not _is_aware_datetime(self.submitted_at):
            raise ValueError("Control operation timestamp must be timezone-aware.")
        if self.progress_percent is not None and (
            isinstance(self.progress_percent, bool)
            or not isinstance(self.progress_percent, (int, float))
            or not 0 <= self.progress_percent <= 100
            or (isinstance(self.progress_percent, float) and not math.isfinite(self.progress_percent))
        ):
            raise ValueError("Operation progress must be between 0 and 100.")
        if self.state == "succeeded" and self.progress_percent != 100:
            raise ValueError("Succeeded operations must have 100 percent progress.")
        if self.state == "failed" and self.error is None:
            raise ValueError("Failed operations require a structured error.")
        if self.error is not None and (
            not isinstance(self.error, ControlError) or self.state != "failed"
        ):
            raise ValueError("Only failed operations may contain a structured error.")
        result = _frozen_mapping(self.result, label="result")
        if self.state != "succeeded" and result:
            raise ValueError("Only succeeded operations may contain result data.")
        object.__setattr__(self, "result", result)
        object.__setattr__(self, "request_context", _frozen_mapping(self.request_context, label="request_context"))
