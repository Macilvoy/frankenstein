from __future__ import annotations
from functools import wraps
import threading

import hashlib
import re
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from core.context.compression import SemanticCompressor
from core.context.llmlingua import LLMLinguaCompressor
from core.environment.manager import EnvironmentManager
from core.context.models import (
    ContextCacheMetrics,
    ContextItem,
    ContextProvenance,
    ContextRequest,
    ContextResult,
    ContextRetrievalMetrics,
    ProviderDiagnostic,
)
from core.context.retrieval import RepositoryRetriever
from core.context.optimization import optimize_context
from core.context.code_intelligence import LocalCodeIntelligence
from core.context.providers import MemoryProvider, KnowledgeProvider, ProviderContextRecord
from core.projects.runtime import ProjectRuntime
from core.resources.task_store import TaskResourceStore


class ContextAssemblyError(RuntimeError):
    """Raised when a context request cannot be safely assembled."""



def _synchronized_context_method(method):
    """Serialize access to mutable context-engine state."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper

class ContextEngine:
    """Deterministic task, project and selectively retrieved context assembler."""

    def __init__(
        self,
        retriever: RepositoryRetriever | None = None,
        *,
        memory_provider: MemoryProvider | None = None,
        knowledge_provider: KnowledgeProvider | None = None,
        semantic_compressor: SemanticCompressor | None = None,
        environment_manager: EnvironmentManager | None = None,
        task_resource_store: TaskResourceStore | None = None,
    ) -> None:
        self.retriever = retriever or RepositoryRetriever()
        self.memory_provider = memory_provider
        self.knowledge_provider = knowledge_provider
        self.environment_manager = environment_manager
        self.task_resource_store = task_resource_store
        self._owns_semantic_compressor = (
            semantic_compressor is None and environment_manager is None
        )

        if semantic_compressor is not None:
            self.semantic_compressor = semantic_compressor
        elif environment_manager is not None:
            self.semantic_compressor = environment_manager.get_runtime_adapter(
                "llmlingua"
            )
            if not callable(getattr(self.semantic_compressor, "compress", None)):
                self.semantic_compressor = None
        else:
            self.semantic_compressor = LLMLinguaCompressor()
        self._code_intelligence: dict[Path, LocalCodeIntelligence] = {}
        self._lock = threading.RLock()

    def build(
        self,
        request: ContextRequest,
        *,
        project_runtime: ProjectRuntime | None = None,
    ) -> ContextResult:
        provider_diagnostics: list[ProviderDiagnostic] = []
        retrieval_metrics = ContextRetrievalMetrics()
        if request.project_id is None and project_runtime is not None:
            raise ContextAssemblyError(
                "A project runtime was supplied for a task without project_id."
            )

        if request.project_id is not None and project_runtime is None:
            raise ContextAssemblyError(
                "The requested project runtime was not supplied."
            )

        if project_runtime is not None:
            if project_runtime.id != request.project_id:
                raise ContextAssemblyError(
                    "Project runtime does not match the requested project_id."
                )

            snapshot = project_runtime.location_snapshot
            if request.checkout_location_id is not None:
                try:
                    requested_location_id = UUID(request.checkout_location_id)
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ContextAssemblyError(
                        "The requested checkout location ID is invalid."
                    ) from exc

                if (
                    snapshot is None
                    or snapshot.location_id != requested_location_id
                ):
                    raise ContextAssemblyError(
                        "Project runtime does not match the pinned checkout location."
                    )


        items: list[ContextItem] = []

        self._add(
            items,
            request,
            category="task",
            title="Task description",
            content=request.task_description,
            provenance=ContextProvenance(
                source_category="task",
                source_name="task_description",
                project_id=request.project_id,
                checkout_location_id=request.checkout_location_id,
                data_class=request.security_context.source_data_classes.get("task"),
            ),
        )

        for index, criterion in enumerate(request.acceptance_criteria, start=1):
            self._add(
                items,
                request,
                category="task",
                title=f"Acceptance criterion {index}",
                content=criterion,
                provenance=ContextProvenance(
                    source_category="task",
                    source_name="acceptance_criteria",
                    project_id=request.project_id,
                    checkout_location_id=request.checkout_location_id,
                    data_class=request.security_context.source_data_classes.get("task"),
                ),
            )


        if request.task_resources:
            if self.task_resource_store is None:
                raise ContextAssemblyError(
                    "Task resources were requested but no trusted task resource store is configured."
                )
            if not request.source_restrictions.permits("resource"):
                raise ContextAssemblyError(
                    "Task resources are pinned but resource context is excluded."
                )
            mandatory_ids = set()
            if project_runtime is not None:
                mandatory_ids = {
                    item.manifest.get("id")
                    for item in project_runtime.resources.resources
                    if item.manifest.get("metadata", {}).get("mandatory") is True
                }
            for reference in request.task_resources:
                if reference.id in mandatory_ids:
                    raise ContextAssemblyError(
                        f"Task resource '{reference.id}' cannot shadow a mandatory built-in resource."
                    )
                try:
                    resolved = self.task_resource_store.resolve(
                        request.task_id, reference
                    )
                except Exception as exc:
                    raise ContextAssemblyError(
                        f"Cannot resolve pinned task resource '{reference.id}@{reference.version}'."
                    ) from exc
                self._add(
                    items,
                    request,
                    category="resource",
                    title=str(resolved.manifest.get("name") or reference.id),
                    content=resolved.content,
                    provenance=ContextProvenance(
                        source_category="resource",
                        source_name="task",
                        resource_id=reference.id,
                        package_path=str(resolved.package_path),
                        content_path=str(resolved.content_path),
                        data_class=request.security_context.source_data_classes.get("resource"),
                    ),
                )

        if project_runtime is not None:
            self._add_project_context(items, request, project_runtime)

        self._add_provider_context(
            items,
            request,
            category="memory",
            provider=self.memory_provider,
            diagnostics=provider_diagnostics,
        )
        self._add_provider_context(
            items,
            request,
            category="knowledge",
            provider=self.knowledge_provider,
            diagnostics=provider_diagnostics,
            project_runtime=project_runtime,
        )

        if project_runtime is not None:
            retrieval_metrics = self._add_repository_context(
                items,
                request,
                project_runtime,
            )

        optimized = optimize_context(
            tuple(items),
            token_budget=request.token_budget,
            execution_role=request.execution_role,
            semantic_compressor=(
                self.semantic_compressor
                if (
                    self.environment_manager is None
                    or self.environment_manager.integration_activation_allowed(
                        "llmlingua"
                    )
                )
                else None
            ),
        )
        return ContextResult(
            task_id=request.task_id,
            project_id=request.project_id,
            checkout_location_id=request.checkout_location_id,
            execution_role=request.execution_role,
            items=optimized.items,
            token_budget=request.token_budget,
            optimization=optimized.metrics,
            provider_diagnostics=tuple(provider_diagnostics),
            cache_metrics=ContextCacheMetrics(**{
                key: value for key, value in self.retriever.file_cache.stats.items()
                if key in ContextCacheMetrics.__dataclass_fields__
            }),
            retrieval_metrics=retrieval_metrics,
        )

    def _add_project_context(
        self,
        items: list[ContextItem],
        request: ContextRequest,
        runtime: ProjectRuntime,
    ) -> None:
        manifest = runtime.config.manifest
        snapshot = runtime.location_snapshot
        location_id = str(snapshot.location_id) if snapshot is not None else None

        project_fields = (
            ("Project name", manifest.get("name")),
            ("Project type", manifest.get("project_type")),
            ("Project description", manifest.get("description")),
        )

        for title, value in project_fields:
            if isinstance(value, str) and value.strip():
                self._add(
                    items,
                    request,
                    category="project",
                    title=title,
                    content=value,
                    provenance=ContextProvenance(
                        source_category="project",
                        source_name="project_manifest",
                        project_id=runtime.id,
                        checkout_location_id=location_id,
                        data_class=request.security_context.source_data_classes.get("project"),
                    ),
                )

        for index, instruction in enumerate(manifest.get("instructions", ()), start=1):
            if isinstance(instruction, str) and instruction.strip():
                self._add(
                    items,
                    request,
                    category="project",
                    title=f"Project instruction {index}",
                    content=instruction,
                    provenance=ContextProvenance(
                        source_category="project",
                        source_name="project_manifest.instructions",
                        project_id=runtime.id,
                        checkout_location_id=location_id,
                        data_class=request.security_context.source_data_classes.get("project"),
                    ),
                )

        for resource in runtime.resources.resources:
            resource_manifest = resource.manifest
            metadata = resource_manifest.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ContextAssemblyError(
                    f"Resource {resource.source!r} has invalid metadata."
                )
            manifest_data_class = metadata.get("data_class")
            if manifest_data_class is not None and (
                not isinstance(manifest_data_class, str)
                or not manifest_data_class.strip()
            ):
                raise ContextAssemblyError(
                    f"Resource {resource.source!r} has invalid metadata.data_class."
                )
            resource_data_class = (
                manifest_data_class
                or request.security_context.source_data_classes.get("resource")
            )
            resource_id = resource_manifest.get("id")
            if not isinstance(resource_id, str) or not resource_id:
                resource_id = resource.package_path.name

            # A task pin is the highest-precedence package for its ID.
            # Mandatory built-ins are rejected earlier and cannot be shadowed.
            if resource_id in {item.id for item in request.task_resources}:
                continue

            self._add(
                items,
                request,
                category="resource",
                title=str(resource_manifest.get("name") or resource_id),
                content=resource.content,
                provenance=ContextProvenance(
                    source_category="resource",
                    source_name=resource.source,
                    project_id=runtime.id,
                    checkout_location_id=location_id,
                    resource_id=resource_id,
                    package_path=str(resource.package_path),
                    content_path=(
                        str(resource.content_path)
                        if resource.content_path is not None
                        else None
                    ),
                    data_class=resource_data_class,
                ),
            )

    def _add_repository_context(
        self,
        items: list[ContextItem],
        request: ContextRequest,
        runtime: ProjectRuntime,
    ) -> ContextRetrievalMetrics:
        if not request.source_restrictions.permits("repository"):
            return ContextRetrievalMetrics()

        snapshot = runtime.location_snapshot
        location_id = str(snapshot.location_id) if snapshot is not None else None

        retrieval_request = self._with_symbol_paths(request, runtime)

        # If non-repository context already fills the budget, do not read files.
        if request.token_budget is not None:
            current = optimize_context(
                tuple(items),
                token_budget=request.token_budget,
                execution_role=request.execution_role,
            )
            if current.metrics.final_estimated_tokens >= request.token_budget:
                return ContextRetrievalMetrics()

        retrieved_files, retrieval_metrics = self.retriever.retrieve_with_metrics(
            retrieval_request,
            runtime,
        )
        for retrieved in retrieved_files:
            self._add(
                items,
                request,
                category="repository",
                title=retrieved.relative_path,
                content=retrieved.content,
                provenance=ContextProvenance(
                    source_category="repository",
                    source_name="repository_file",
                    project_id=runtime.id,
                    checkout_location_id=location_id,
                    content_path=retrieved.relative_path,
                    data_class=request.security_context.source_data_classes.get("repository"),
                ),
            )

            # Do not stop at a temporarily full budget: later, smaller files
            # may still fit. The bounded retriever caps total work and bytes.

        return retrieval_metrics

    @_synchronized_context_method
    def invalidate_cache(
        self,
        source_root: str | Path | None = None,
    ) -> None:
        """Invalidate one checkout's code index, or all cached indexes."""
        if source_root is None:
            providers = tuple(self._code_intelligence.values())
            self._code_intelligence.clear()
        else:
            root = Path(source_root).resolve()
            provider = self._code_intelligence.pop(root, None)
            providers = (provider,) if provider is not None else ()

        self.retriever.file_cache.invalidate(source_root)

        for provider in providers:
            if provider is not None:
                provider.invalidate()

    @_synchronized_context_method
    def _with_symbol_paths(
        self,
        request: ContextRequest,
        runtime: ProjectRuntime,
    ) -> ContextRequest:
        """Add bounded symbol-related paths without changing caller priority."""
        description = "\n".join((
            request.task_description,
            *request.context_requirements,
            *request.acceptance_criteria,
        ))

        # Paths explicitly named in backticks should be retrieved first.
        # Only relative, traversal-free repository paths are admitted.
        requested_paths = list(request.requested_paths)
        path_suffixes = {
            ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go",
            ".java", ".cs", ".cpp", ".h", ".md", ".rst", ".txt", ".json",
            ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".sql",
            ".ps1", ".bat", ".cmd", ".mjs", ".cjs", ".html", ".css", ".scss",
            ".sh", ".vue", ".svelte",
        }
        seen_paths = {Path(value).as_posix().casefold() for value in requested_paths}
        for raw_path in re.findall(r"`([^`]+)`", description):
            candidate = Path(raw_path.strip())
            normalized = candidate.as_posix()
            if (
                candidate.is_absolute()
                or ".." in candidate.parts
                or candidate.suffix.casefold() not in path_suffixes
            ):
                continue
            if normalized.casefold() not in seen_paths:
                requested_paths.append(normalized)
                seen_paths.add(normalized.casefold())
            if len(requested_paths) >= 16:
                break
        if tuple(requested_paths) != request.requested_paths:
            request = replace(request, requested_paths=tuple(requested_paths))

        symbol_queries = list(request.requested_symbols)
        if not symbol_queries:
            # Automatically activate the local symbol index when the task
            # names code-like identifiers. Ordinary prose does not trigger a
            # repository-wide index build.
            explicit = re.findall(
                r"`([A-Za-z_][A-Za-z0-9_.]*)`|"
                r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])|"
                r"(?<![A-Za-z0-9_])([A-Z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)(?![A-Za-z0-9_])|"
                r"(?<![A-Za-z0-9_])([a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)(?![A-Za-z0-9_])|"
                r"(?<![A-Za-z0-9_])([a-z_][A-Za-z0-9_]{2,})\s*\(",
                description,
            )
            ignored_calls = {"if", "for", "while", "switch", "catch", "return", "print"}
            for groups in explicit:
                candidate = next((value for value in groups if value), "")
                if (
                    candidate
                    and candidate not in ignored_calls
                    and "/" not in candidate
                    and "\\" not in candidate
                    and candidate not in symbol_queries
                ):
                    symbol_queries.append(candidate)
                if len(symbol_queries) >= 8:
                    break
        if not symbol_queries:
            return request

        root = runtime.config.source_root.resolve()
        provider = self._code_intelligence.get(root)
        if provider is None:
            provider = LocalCodeIntelligence(root)
            self._code_intelligence[root] = provider

        derived: list[str] = []
        seen = {Path(p).as_posix().casefold() for p in request.requested_paths}

        def add(path: str) -> None:
            normalized = Path(path).as_posix()
            candidate = Path(normalized)
            if candidate.is_absolute() or ".." in candidate.parts:
                return
            key = normalized.casefold()
            if key not in seen and len(derived) < 32:
                seen.add(key)
                derived.append(normalized)

        def add_import_target(module: str) -> None:
            if not module or module.startswith("."):
                return
            module_path = Path(*module.split("."))
            for candidate in (module_path.with_suffix(".py"), module_path / "__init__.py"):
                if (root / candidate).is_file():
                    add(candidate.as_posix())
                    return

        for query in symbol_queries[:8]:
            for symbol in provider.search_symbols(query)[:8]:
                add(symbol.file_path)

                for reference in provider.find_references(symbol.name)[:20]:
                    add(reference.file_path)
                for caller in provider.get_callers(symbol.name)[:20]:
                    add(caller.file_path)

                for imported in provider.get_imports(symbol.file_path)[:20]:
                    add_import_target(imported.module)
                    for imported_name in imported.imported_names[:8]:
                        for dependency in provider.search_symbols(imported_name)[:2]:
                            add(dependency.file_path)

                if len(derived) >= 32:
                    break
            if len(derived) >= 32:
                break

        if not derived:
            return request
        return replace(
            request,
            requested_paths=request.requested_paths + tuple(derived),
        )


    def _add_provider_context(
        self,
        items: list[ContextItem],
        request: ContextRequest,
        *,
        category: str,
        provider: MemoryProvider | KnowledgeProvider | None,
        diagnostics: list[ProviderDiagnostic],
        project_runtime: ProjectRuntime | None = None,
    ) -> None:
        required = category in request.required_sources

        def report(status: str, message: str, **counts: int) -> None:
            diagnostics.append(
                ProviderDiagnostic(
                    category=category,
                    status=status,
                    message=message,
                    required=required,
                    **counts,
                )
            )

        if not request.source_restrictions.permits(category):
            if required:
                report("restricted", "Required source is excluded by source restrictions.")
            return

        if provider is None:
            if required:
                report("not_configured", "Required provider is not configured.")
            return

        try:
            project_retriever = getattr(provider, "retrieve_for_project", None)
            if callable(project_retriever) and category == "knowledge":
                records = project_retriever(request, project_runtime)
            else:
                records = provider.retrieve(request)
        except Exception as exc:
            # Preserve actionable local diagnostics without allowing common
            # credential values echoed by HTTP clients to reach task output.
            detail = " ".join(str(exc).split())[:240]
            detail = re.sub(
                r"(?i)(api[_ -]?key|authorization|token|password)\\s*[:=]\\s*[^,;\\s]+",
                r"\\1=[redacted]",
                detail,
            )
            detail = re.sub(r"(?i)bearer\\s+[^,;\\s]+", "Bearer [redacted]", detail)
            suffix = f": {detail}" if detail else ""
            report(
                "unavailable",
                f"Provider retrieval failed ({type(exc).__name__}){suffix}",
            )
            return

        if not isinstance(records, (tuple, list)):
            report("invalid_response", "Provider returned an unsupported response structure.")
            return

        received = len(records)
        if any(not isinstance(record, ProviderContextRecord) for record in records):
            report(
                "invalid_response",
                "Provider returned an unsupported record type; batch rejected.",
                records_received=received,
                records_rejected_invalid=received,
            )
            return

        admitted = 0
        rejected_scope = 0
        rejected_invalid = 0
        allowed_classes = request.security_context.permitted_data_classes
        granted_scopes = request.security_context.authorization_scopes

        for record in records:
            required_strings = (
                record.record_id,
                record.title,
                record.content,
                record.source_name,
            )
            optional_strings = (
                record.project_id,
                record.checkout_location_id,
                record.resource_id,
                record.package_path,
                record.content_path,
                record.data_class,
            )

            record_scopes = record.required_authorization_scopes
            if (
                any(not isinstance(value, str) or not value.strip()
                    for value in required_strings)
                or any(value is not None and (
                    not isinstance(value, str) or not value.strip()
                ) for value in optional_strings)
                or not isinstance(record_scopes, tuple)
                or any(
                    not isinstance(scope, str) or not scope.strip()
                    for scope in record_scopes
                )
            ):
                rejected_invalid += 1
                continue

            if record.project_id != request.project_id:
                rejected_scope += 1
                continue

            # Project-wide records (no checkout ID) are intentionally
            # shared across checkouts of this same project. Records pinned
            # to a checkout are admitted only for that exact checkout.
            if (
                record.checkout_location_id is not None
                and record.checkout_location_id != request.checkout_location_id
            ):
                rejected_scope += 1
                continue

            if not set(record_scopes).issubset(granted_scopes):
                rejected_scope += 1
                continue

            if allowed_classes and record.data_class not in allowed_classes:
                rejected_scope += 1
                continue

            before = len(items)
            self._add(
                items,
                request,
                category=category,
                title=record.title,
                content=record.content,
                provenance=ContextProvenance(
                    source_category=category,
                    source_name=record.source_name,
                    project_id=record.project_id,
                    checkout_location_id=record.checkout_location_id,
                    resource_id=record.resource_id,
                    package_path=record.package_path,
                    content_path=record.content_path,
                    external_record_id=record.record_id,
                    data_class=record.data_class,
                ),
            )
            if len(items) > before:
                admitted += 1
            else:
                rejected_invalid += 1

        counts = {
            "records_received": received,
            "records_admitted": admitted,
            "records_rejected_scope": rejected_scope,
            "records_rejected_invalid": rejected_invalid,
        }

        if received == 0:
            status = "empty"
        elif admitted == 0 and rejected_scope:
            status = "scope_mismatch"
        elif admitted == 0 and rejected_invalid:
            status = "invalid_records"
        elif rejected_scope or rejected_invalid:
            status = "partial"
        else:
            status = "available"

        message = (
            f"Received {received}; admitted {admitted}; "
            f"rejected for scope or authorization {rejected_scope}; "
            f"rejected as invalid {rejected_invalid}."
        )
        report(status, message, **counts)

    @staticmethod
    def _add(
        items: list[ContextItem],
        request: ContextRequest,
        *,
        category: str,
        title: str,
        content: str,
        provenance: ContextProvenance,
    ) -> None:
        if not request.source_restrictions.permits(category):
            return
        if not content.strip():
            return

        allowed_classes = request.security_context.permitted_data_classes
        if allowed_classes and provenance.data_class not in allowed_classes:
            return

        digest = hashlib.sha256(
            f"{category}\0{title}\0{content}".encode("utf-8")
        ).hexdigest()[:20]

        items.append(
            ContextItem(
                id=f"ctx_{digest}",
                category=category,
                title=title,
                content=content,
                provenance=provenance,
            )
        )

    def start(self) -> tuple[str, ...]:
        """Activate available local providers once for the application session.

        Provider startup failures remain visible diagnostics. A provider that
        is required by a particular request still fails that request through
        its normal required-source contract; optional providers do not prevent
        the worker from becoming ready.
        """
        diagnostics: list[str] = []
        for name, provider in (
            ("Hindsight", self.memory_provider),
            ("OpenWiki", self.knowledge_provider),
        ):
            activate = getattr(provider, "start", None)
            if not callable(activate):
                continue
            try:
                message = activate()
                if isinstance(message, str) and message.strip():
                    diagnostics.append(message)
            except Exception as exc:
                detail = " ".join(str(exc).split())[:300]
                suffix = f": {detail}" if detail else ""
                diagnostics.append(
                    f"{name} startup unavailable: {type(exc).__name__}{suffix}"
                )
        return tuple(diagnostics)

    def close(self) -> None:
        """Release resources owned by this ContextEngine."""
        self.invalidate_cache()

        provider_failures = []
        for name, provider in (
            ("Hindsight", self.memory_provider),
            ("OpenWiki", self.knowledge_provider),
        ):
            close = getattr(provider, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    provider_failures.append(
                        f"{name}: {type(exc).__name__}"
                    )

        if self._owns_semantic_compressor:
            close = getattr(self.semantic_compressor, "close", None)
            if callable(close):
                close()

        if provider_failures:
            raise RuntimeError(
                "Context provider shutdown encountered errors: "
                + "; ".join(provider_failures)
            )

    def __enter__(self) -> "ContextEngine":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
