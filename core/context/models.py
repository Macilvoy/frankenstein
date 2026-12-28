from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from core.orchestrator.models import TaskRequest, TaskResourceReference


CONTEXT_SOURCE_CATEGORIES = frozenset({"task", "project", "resource", "repository", "memory", "knowledge"})


@dataclass(frozen=True)
class SourceRestrictions:
    """Controls which context source categories may be assembled."""

    allowed_sources: frozenset[str] | None = None
    excluded_sources: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        allowed = self.allowed_sources
        excluded = self.excluded_sources

        if allowed is not None:
            unknown = allowed - CONTEXT_SOURCE_CATEGORIES
            if unknown:
                raise ValueError(f"Unknown allowed context sources: {sorted(unknown)}")

        unknown = excluded - CONTEXT_SOURCE_CATEGORIES
        if unknown:
            raise ValueError(f"Unknown excluded context sources: {sorted(unknown)}")



    def permits(self, source: str) -> bool:
        if source not in CONTEXT_SOURCE_CATEGORIES:
            return False
        if source in self.excluded_sources:
            return False
        return self.allowed_sources is None or source in self.allowed_sources


@dataclass(frozen=True)
class ContextSecurity:
    """Non-secret authorization metadata used during context preparation."""

    authorization_scopes: tuple[str, ...] = ()
    permitted_data_classes: tuple[str, ...] = ()
    source_data_classes: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, values in (
            ("authorization_scopes", self.authorization_scopes),
            ("permitted_data_classes", self.permitted_data_classes),
        ):
            if not isinstance(values, tuple) or any(
                not isinstance(value, str) or not value.strip()
                for value in values
            ):
                raise ValueError(f"{name} must contain non-empty strings.")
            if len(set(values)) != len(values):
                raise ValueError(f"{name} must not contain duplicates.")

        if not isinstance(self.source_data_classes, Mapping):
            raise ValueError("source_data_classes must be a mapping.")

        supported = CONTEXT_SOURCE_CATEGORIES
        for source, data_class in self.source_data_classes.items():
            if source not in supported:
                raise ValueError(
                    f"Unsupported source classification category: {source!r}"
                )
            if not isinstance(data_class, str) or not data_class.strip():
                raise ValueError(
                    f"Classification for {source!r} must be non-empty."
                )


@dataclass(frozen=True)
class ContextRequest:
    """A context request; task state remains owned by the orchestrator."""

    task_id: str
    task_description: str
    project_id: str | None = None
    checkout_location_id: str | None = None
    acceptance_criteria: tuple[str, ...] = ()
    execution_role: str | None = None
    context_requirements: tuple[str, ...] = ()
    requested_paths: tuple[str, ...] = ()
    requested_symbols: tuple[str, ...] = ()
    token_budget: int | None = None
    model_constraints: Mapping[str, object] = field(default_factory=dict)
    source_restrictions: SourceRestrictions = field(
        default_factory=SourceRestrictions
    )
    security_context: ContextSecurity = field(default_factory=ContextSecurity)
    required_sources: tuple[str, ...] = ()
    task_resources: tuple[TaskResourceReference, ...] = ()

    @classmethod
    def from_task_request(cls, task_id: str, task_request: TaskRequest) -> "ContextRequest":
        """Create context scope from the durable orchestrator task request."""
        if not isinstance(task_request, TaskRequest):
            raise TypeError("task_request must be a TaskRequest.")
        return cls(
            task_id=task_id,
            task_description=task_request.request,
            project_id=task_request.project_id,
            checkout_location_id=task_request.checkout_id,
            acceptance_criteria=task_request.acceptance_criteria,
            task_resources=task_request.task_resources,
        )

    def __post_init__(self) -> None:
        if not isinstance(self.task_resources, tuple) or any(
            not isinstance(item, TaskResourceReference) for item in self.task_resources
        ):
            raise TypeError("task_resources must contain TaskResourceReference values.")
        task_resource_ids = [item.id for item in self.task_resources]
        if len(task_resource_ids) != len(set(task_resource_ids)):
            raise ValueError("Task resource IDs must be unique.")
        if not self.task_id.strip():
            raise ValueError("task_id must not be empty.")
        if not self.task_description.strip():
            raise ValueError("task_description must not be empty.")
        if self.project_id is not None and not self.project_id.strip():
            raise ValueError("project_id must be non-empty when supplied.")
        if self.checkout_location_id is not None:
            if not self.checkout_location_id.strip():
                raise ValueError("checkout_location_id must be non-empty.")
            if self.project_id is None:
                raise ValueError("checkout_location_id requires project_id.")
        for name, values in (
            ("requested_paths", self.requested_paths),
            ("requested_symbols", self.requested_symbols),
        ):
            if not isinstance(values, tuple) or any(
                not isinstance(value, str) or not value.strip()
                for value in values
            ):
                raise ValueError(f"{name} must contain non-empty strings.")
        if self.execution_role is not None and (
            not isinstance(self.execution_role, str) or not self.execution_role.strip()
        ):
            raise ValueError("execution_role must be None or a non-empty string.")
        if self.token_budget is not None and (
            isinstance(self.token_budget, bool)
            or not isinstance(self.token_budget, int)
            or self.token_budget <= 0
        ):
            raise ValueError("token_budget must be a positive integer.")
        if not isinstance(self.model_constraints, Mapping):
            raise ValueError("model_constraints must be a mapping.")
        if not isinstance(self.source_restrictions, SourceRestrictions):
            raise TypeError("source_restrictions must be SourceRestrictions.")
        if not isinstance(self.security_context, ContextSecurity):
            raise TypeError("security_context must be ContextSecurity.")
        if not isinstance(self.required_sources, tuple):
            raise TypeError("required_sources must be a tuple.")

        supported_required_sources = {"memory", "knowledge"}
        if any(
            not isinstance(source, str)
            or source not in supported_required_sources
            for source in self.required_sources
        ):
            raise ValueError(
                "required_sources may contain only memory and knowledge."
            )
        if len(set(self.required_sources)) != len(self.required_sources):
            raise ValueError("required_sources must not contain duplicates.")


@dataclass(frozen=True)
class ContextProvenance:
    source_category: str
    source_name: str
    project_id: str | None = None
    checkout_location_id: str | None = None
    resource_id: str | None = None
    package_path: str | None = None
    content_path: str | None = None
    external_record_id: str | None = None
    data_class: str | None = None


@dataclass(frozen=True)
class ContextItem:
    id: str
    category: str
    title: str
    content: str
    provenance: ContextProvenance
    original_content: str | None = None


@dataclass(frozen=True)
class ContextOptimizationMetrics:
    original_estimated_tokens: int = 0
    final_estimated_tokens: int = 0
    deduplicated_items: int = 0
    omitted_items: int = 0
    budget_exceeded: bool = False
    optimization_ms: float = 0.0
    compressed_items: int = 0
    rejected_compressions: int = 0
    compression_attempted_items: int = 0
    compression_tokens_saved: int = 0
    compression_ms: float = 0.0



@dataclass(frozen=True)
class ProviderDiagnostic:
    category: str
    status: str
    message: str
    required: bool = False
    records_received: int = 0
    records_admitted: int = 0
    records_rejected_scope: int = 0
    records_rejected_invalid: int = 0


@dataclass(frozen=True)
class ContextCacheMetrics:
    entries: int = 0
    bytes: int = 0
    hits: int = 0
    misses: int = 0
    evictions: int = 0


@dataclass(frozen=True)
class ContextRetrievalMetrics:
    requested_path_count: int = 0
    requested_paths_found: int = 0
    requested_paths_retrieved: int = 0
    retrieved_file_count: int = 0
    retrieved_bytes: int = 0

    @property
    def requested_path_coverage(self) -> float | None:
        if self.requested_path_count == 0:
            return None
        return self.requested_paths_retrieved / self.requested_path_count


@dataclass(frozen=True)
class ContextResult:
    task_id: str
    project_id: str | None
    checkout_location_id: str | None
    execution_role: str | None
    items: tuple[ContextItem, ...]
    token_budget: int | None = None
    optimization: ContextOptimizationMetrics = field(
        default_factory=ContextOptimizationMetrics
    )
    provider_diagnostics: tuple[ProviderDiagnostic, ...] = ()
    cache_metrics: ContextCacheMetrics = field(default_factory=ContextCacheMetrics)
    retrieval_metrics: ContextRetrievalMetrics = field(default_factory=ContextRetrievalMetrics)
    preparation_ms: float = 0.0

    @property
    def is_empty(self) -> bool:
        return not self.items

    @property
    def required_provider_failures(self) -> tuple[ProviderDiagnostic, ...]:
        return tuple(
            diagnostic
            for diagnostic in self.provider_diagnostics
            if diagnostic.required and diagnostic.status != "available"
        )

    @property
    def required_providers_satisfied(self) -> bool:
        return not self.required_provider_failures
