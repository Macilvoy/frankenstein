"""Trusted execution identity supplied by orchestration, never by wire input."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BrokerExecutionContext:
    """Identity copied from trusted orchestration state, never model arguments."""

    execution_id: str
    task_id: str
    role: str
    harness: str
    requester_id: str
    requester_kind: str
    project_id: str

    def __post_init__(self):
        for field in (
            "execution_id", "task_id", "role", "harness",
            "requester_id", "project_id",
        ):
            value = getattr(self, field)
            limit = 256 if field in {"execution_id", "task_id", "requester_id", "project_id"} else 128
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > limit
                or any(ord(ch) < 32 for ch in value)
            ):
                raise ValueError("Invalid trusted execution context.")
        if self.requester_kind not in {"human", "agent", "system"}:
            raise ValueError("Invalid trusted requester kind.")

