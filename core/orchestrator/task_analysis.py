"""Typed advisory task-analysis contracts."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Protocol

from core.orchestrator.models import TaskRequest
from core.policies.authorization import validate_approver_identity


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def task_request_fingerprint(request: TaskRequest) -> str:
    """Return a stable digest binding an approval to the exact persisted request."""
    if not isinstance(request, TaskRequest):
        raise TypeError("request must be a TaskRequest")
    return _fingerprint(asdict(request))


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
        if isinstance(self.confidence, bool) or not isinstance(self.confidence, (int, float)) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("Analysis confidence must be between 0 and 1")
        if not isinstance(self.analyzer_id, str) or not self.analyzer_id.strip():
            raise ValueError("Analyzer identifier must be non-empty")


def task_analysis_fingerprint(analysis: TaskAnalysis) -> str:
    """Return a stable digest of suggestions and their evidence provenance."""
    if not isinstance(analysis, TaskAnalysis):
        raise TypeError("analysis must be a TaskAnalysis")
    return _fingerprint(asdict(analysis))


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


@dataclass(frozen=True, slots=True)
class ApprovedTaskAnalysis:
    """Explicitly approved planning inputs bound to one request and analysis."""

    task_type: str | None
    required_capabilities: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    approved_by: str
    analyzer_id: str
    request_fingerprint: str
    analysis_fingerprint: str

    def __post_init__(self) -> None:
        if self.task_type is not None and (
            not isinstance(self.task_type, str) or not self.task_type.strip()
        ):
            raise ValueError("Approved task type must be non-empty when supplied")
        for name in ("required_capabilities", "acceptance_criteria"):
            values = getattr(self, name)
            if not isinstance(values, tuple) or any(
                not isinstance(value, str) or not value.strip() for value in values
            ):
                raise ValueError(f"{name} must be a tuple of non-empty strings")
        if len({value.casefold() for value in self.required_capabilities}) != len(
            self.required_capabilities
        ):
            raise ValueError("Approved capabilities must be unique")
        object.__setattr__(self, "approved_by", validate_approver_identity(self.approved_by))
        for name in ("analyzer_id", "request_fingerprint", "analysis_fingerprint"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")

    def to_event_payload(self) -> dict[str, object]:
        """Return a non-secret durable record without copying source excerpts."""
        return {
            "schema_version": 1,
            "task_type": self.task_type,
            "required_capabilities": list(self.required_capabilities),
            "acceptance_criteria": list(self.acceptance_criteria),
            "analyzer_id": self.analyzer_id,
            "request_fingerprint": self.request_fingerprint,
            "analysis_fingerprint": self.analysis_fingerprint,
        }


def validate_approved_task_analysis(
    request: TaskRequest,
    analysis: TaskAnalysis,
    approved: ApprovedTaskAnalysis,
) -> ApprovedTaskAnalysis:
    """Reject reuse when either the request or analyzed evidence has changed."""
    validate_task_analysis(request, analysis)
    if not isinstance(approved, ApprovedTaskAnalysis):
        raise TypeError("approved must be an ApprovedTaskAnalysis")
    if approved.request_fingerprint != task_request_fingerprint(request):
        raise ValueError("Approved task analysis is stale for the current request")
    if approved.analysis_fingerprint != task_analysis_fingerprint(analysis):
        raise ValueError("Approved task analysis is stale for the current analysis")
    if approved.analyzer_id != analysis.analyzer_id:
        raise ValueError("Approved task analysis analyzer does not match")
    return approved


class ExplicitTaskAnalyzer:
    """Conservative no-model analyzer that preserves only user-authored criteria."""

    def analyze(self, request: TaskRequest) -> TaskAnalysis:
        if not isinstance(request, TaskRequest):
            raise TypeError("request must be a TaskRequest")
        return TaskAnalysis(
            acceptance_criteria=request.acceptance_criteria,
            evidence=tuple(
                TaskEvidence("acceptance_criteria", criterion)
                for criterion in request.acceptance_criteria
            ),
            confidence=1.0,
            analyzer_id="explicit-request",
        )


def analyze_task_request(
    request: TaskRequest,
    analyzer: TaskAnalyzer,
) -> TaskAnalysis:
    """Run an explicitly supplied analyzer and validate evidence provenance."""
    if not isinstance(request, TaskRequest):
        raise TypeError("request must be a TaskRequest")
    if not callable(getattr(analyzer, "analyze", None)):
        raise TypeError("analyzer must implement analyze(request)")
    result = analyzer.analyze(request)
    return validate_task_analysis(request, result)


def approve_task_analysis(
    request: TaskRequest,
    analysis: TaskAnalysis,
    *,
    approved_by: str,
    task_type: str | None,
    required_capabilities: tuple[str, ...],
    acceptance_criteria: tuple[str, ...],
) -> ApprovedTaskAnalysis:
    """Create planning inputs only from values explicitly supplied at approval."""
    validate_task_analysis(request, analysis)
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise ValueError("approved_by must be non-empty")
    return ApprovedTaskAnalysis(
        task_type=task_type,
        required_capabilities=required_capabilities,
        acceptance_criteria=acceptance_criteria,
        approved_by=approved_by,
        analyzer_id=analysis.analyzer_id,
        request_fingerprint=task_request_fingerprint(request),
        analysis_fingerprint=task_analysis_fingerprint(analysis),
    )
