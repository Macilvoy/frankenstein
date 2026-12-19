"""Typed advisory task-analysis contracts."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from core.orchestrator.models import TaskRequest


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    """Source excerpt supporting an analysis suggestion."""

    source_field: str
    excerpt: str
    start: int | None = None
    end: int | None = None

    def __post_init__(self) -> None:
        allowed = {"request", "intended_outcome", "explicit_requirements", "acceptance_criteria", "user_constraints"}
        if self.source_field not in allowed:
            raise ValueError("Unsupported task evidence source field")
        if not isinstance(self.excerpt, str) or not self.excerpt.strip():
            raise ValueError("Task evidence excerpt must be non-empty")
        if (self.start is None) != (self.end is None):
            raise ValueError("Evidence offsets must be supplied together")
        if self.start is not None:
            if self.source_field != "request":
                raise ValueError("Offsets are supported only for the request field")
            if self.start < 0 or self.end <= self.start:
                raise ValueError("Evidence offsets are invalid")


@dataclass(frozen=True, slots=True)
class TaskAnalysis:
    """Untrusted/advisory interpretation; suggestions are never hard constraints."""

    suggested_task_type: str | None = None
    suggested_capabilities: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    evidence: tuple[TaskEvidence, ...] = ()
    confidence: float = 0.0
    analyzer_id: str = "unspecified"

    def __post_init__(self) -> None:
        if self.suggested_task_type is not None and (
            not isinstance(self.suggested_task_type, str) or not self.suggested_task_type.strip()
        ):
            raise ValueError("Suggested task type must be a non-empty string")
        for name in ("suggested_capabilities", "acceptance_criteria"):
            values = getattr(self, name)
            if not isinstance(values, tuple) or any(not isinstance(x, str) or not x.strip() for x in values):
                raise ValueError(f"{name} must be a tuple of non-empty strings")
        if len({x.casefold() for x in self.suggested_capabilities}) != len(self.suggested_capabilities):
            raise ValueError("Suggested capabilities must be unique")
        if not isinstance(self.evidence, tuple) or any(not isinstance(x, TaskEvidence) for x in self.evidence):
            raise TypeError("evidence must contain TaskEvidence values")
        if not isinstance(self.confidence, (int, float)) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("Analysis confidence must be between 0 and 1")
        if not isinstance(self.analyzer_id, str) or not self.analyzer_id.strip():
            raise ValueError("Analyzer identifier must be non-empty")


def validate_task_analysis(request: TaskRequest, analysis: TaskAnalysis) -> TaskAnalysis:
    """Verify that every cited excerpt exists in the supplied task request.

    This validates provenance, not semantic correctness. Suggestions remain
    advisory even after their evidence has been checked.
    """
    if not isinstance(request, TaskRequest):
        raise TypeError("request must be a TaskRequest")
    if not isinstance(analysis, TaskAnalysis):
        raise TypeError("analysis must be a TaskAnalysis")

    for item in analysis.evidence:
        source = getattr(request, item.source_field)
        candidates = source if isinstance(source, tuple) else (source,)
        if item.start is not None:
            if item.end > len(request.request):
                raise ValueError("Evidence offsets exceed the request length")
            if request.request[item.start:item.end] != item.excerpt:
                raise ValueError("Evidence excerpt does not match its request offsets")
        elif not any(item.excerpt in candidate for candidate in candidates):
            raise ValueError("Evidence excerpt is not present in its source field")
    return analysis


class TaskAnalyzer(Protocol):
    """Produces advisory analysis without executing the task."""

    def analyze(self, request: TaskRequest) -> TaskAnalysis:
        ...
